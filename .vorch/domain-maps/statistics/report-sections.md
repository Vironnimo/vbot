# Statistics report sections

Field-level contracts of `StatisticsService.report` sections (`core/statistics/_sections/`). The root map `statistics.md` owns the section API and the domain invariants, `statistics/reconcile-and-aggregates.md` the aggregate tier; this file owns what each section returns, the report-wide shapes, the diagnostics heuristics and which WebUI tab asks which section. The WebUI panels and `vbot statistics` read these fields, so a rename breaks both. The WebUI shows token totals without estimate markers. Diagnostics counts calls with estimated tokens per Model.

The RPC route is `server/rpc/statistics_methods.py`. A module per section in
`core/statistics/_sections/` supplies the builders. The server validates
`usage_detail` (`full`, `summary` or `calls`) and the boolean
`sparse_usage_series` even when the request omits Usage.

Report-wide rules:

- **Row identity:** An Extension participant is identified by its group and participant id. Its displayed Agent is the Extension actor, so different participant Sessions can have identical displayed Agent, Session and Run ids. Run tables and per-Session Compaction counts keep these Sessions distinct by generation. Run rankings and activity pages break start-time ties by generation and Run id, recent requests by call id, so an index rebuild preserves the order.
- **Windows** are half-open and, except for the measurement period below, hour-aligned: Bounds are compared as UTC instants, then `since` is floored and `until` ceiled to a UTC hour. `window` echoes the effective bounds. The WebUI shows the returned `since` next to the range selector for presets with a start. Hour-keyed aggregates and instant-keyed facts select with the same bounds, so all sections of one report cover the same time. `previous` is the window of equal length ending at `since` (none without `since`; an open `until` ends at the end of the current hour). A Run belongs to the window it started in.
- **Boundary dates:** Hour buckets floor negative UTC instants too. A previous comparison is omitted when its equal-length window would precede the earliest representable instant. A bound that cannot be aligned or displayed in the selected zone returns `invalid_request`.
- **Attribution instants.** Use canonical microseconds. Session diagnostics use Message timestamps, Tool counts use invocation starts, requests use attempt starts and imported calls use retained Message times. Non-canonical stored timestamps fail validation.
- **Run activity.** `statistics.run_activity` (`_run_activity.py`) requires explicit offsets and uses exact half-open overlap bounds without hour alignment. It returns the total and at most 200 listed Runs per page, including Extension participants, newest start first. A zero-duration Run appears at its start. An empty interval returns no Runs. An open Run overlaps every nonempty interval ending after its start and has null `completed_at` and `duration_ms`. Token totals and Models cover the whole Run (`statistics/reconcile-and-aggregates.md` -> Run requests). The WebUI Limits tab compares these Runs with the selected Provider history interval. Both Limits and the Overview strip read `provider.usage` directly, and Limits also reads `provider.usage_history` (`providers/usage.md`).
  The HTTP-only `include_revision` option supplies an opaque `revision` for a multi-page selection. It covers the ordered Run rows and their Session generations independently of the page. Clients combining pages reject a changed or missing revision.
- **Series** (overview and usage `series`, runs `daily`, errors `daily`) have one point per bucket, and `window.bucket` names the bucket: `hour` for a window of at most 48 hours (an open `until` counts to the end of the current hour), else `day` (also all-time). A day point is keyed `date` and uses the IANA `timezone`; an hour point is keyed `hour_start`, the canonical UTC timestamp of the hour, and the WebUI labels it in the Settings zone, including the UTC offset for repeated hours. Dense series fill empty buckets with zeros (sparse Usage below). A date skipped entirely by a zone change has no bucket. An all-time series starts at the first active hour, an open end runs to the current hour. The `daily` names stay for hour buckets too. Run starts and Session errors use their exact timestamps for local dates and hours, including fractional offsets. Usage totals use the local date of each UTC hour's start because the cube has hourly resolution.
- **Money** is summed as integer nano-USD and converted to USD floats once. `null` means unknown, never 0: a cost is null when calls exist and none is priced, a Run's cost when every one of its requests is unpriced. The WebUI applies the same rule when combining days into weeks and months. Days without calls contribute no pricing evidence. An active period with zero or unknown cost still shows its trend data table. Cost rankings put the highest known cost first, unknown cost last, then calls and key.
- **Percentiles** are nearest-rank over `agg_runs` rows (exact; durations and costs of finished Runs only) and approximate for Tools (the histogram's nearest-rank sample placed geometrically inside its bucket, clamped to the bucket and the Tool's `max_ms`).
- **Shared shapes.** `_sections/common.py` defines `Totals.json` and RunRow
  (`ReportContext.run_row`). See `statistics.md` -> Conventions for token
  accounting and the title precedence used for `session_title` on every
  per-Session row. An untitled Session has a null title.
  `unreported_calls` counts requests missing either token counter. Known
  partial counters still contribute. Diagnostics counts a request with an
  estimated input or output in `estimated_token_calls` even if the other
  counter is missing. `failed_calls` excludes `completed`
  and `started`. The rounded mean `avg_duration_ms` covers only the
  `duration_calls` timed requests and is null without any (`usage.md` -> Failures).
- **Cost evidence.** `cost_usd` sums reported and estimated amounts from
  disjoint calls. Each subtotal is null without a call of that source.
  `uncached_cost_usd` is null without estimates and zero when estimates
  exist but no catalog-priced amount is exposed to missing cache counters
  (`statistics/cost-accounting.md`). List price and allowance each sum
  only calls reporting that figure and are null without one.
- **Output measurements:** `speed_by_basis` lists the available `streaming`, historical `effective` (throughput including wait), and `provider` (native decode) groups, in that order. Within each basis, divide summed tokens by summed seconds and round to one decimal. The scalar rate, `speed_*` totals and `estimated_speed_calls` describe the same streaming samples as the Chat footer. Legacy stream windows (`output`, `answer` or unspecified basis) carry no weight. Reconstruction pairs a completed historical Chat ledger duration with its retained Assistant entry by call id. The import confirms the output count is measured, matches, and belongs to a complete response without evidence of a wire repair. Historical Tool results marked `tool_call_truncated` or `tool_call_rejected` identify an incomplete or unsafe Provider response and exclude both rates even when the Assistant lacks an interruption flag. It retains that evidence in the ledger across later Session deletion. The last output arrival alone is insufficient. See `chat/usage.md` under Output speed. `first_token_calls` counts observed first-token times independently of speed. `avg_first_token_ms` is their rounded mean. The totals and each breakdown in the Usage section also carry exact nearest-rank `first_token_p50_ms` and `first_token_p95_ms`, null without observations. Other Totals retain the mean and coverage. A Provider row can combine multiple Models and workloads.

## Section semantics

- **overview** compares totals and Run outcomes with the previous window.
  Only Runs of origin `user` contribute to `user_runs`, including duration
  and cost p50/p90 and median time to first visible text. Count active
  Session addresses with a Run or request.
  Active Agents exclude Extension actors and standalone requests.
  The origin breakdown includes background requests and counts Run starts.
  Top Agents and Models rank five by cost. Model rows include cache figures.
  The cancelled cost insight requires at least 5% of in-window request
  spend to come from cancelled Runs, including Runs that started earlier.
  A Tool triggers the rejection insight at 25% or more rejections across
  at least 20 calls to that Tool. Other insights require at least 25%
  uncached share of estimated value, 60% of spend held by the top 10% of
  at least ten priced Runs, 20 failed attempts in an hour or 100 iterations
  in one Run. The top Run share includes the number of priced Runs and
  all Runs, so a known subtotal never implies complete coverage. A failure
  burst identifies a Model only when it leads alone. It reports the peak
  failure count per Model and the number of Models at that count.
- **activity** lists local dates with Runs or requests in ascending order.
  Only a user's Run (`user` or `channel` origin) makes a day active.
  Count User messages, Sessions and Agents only for those Runs. Token
  totals sum all ledger input and output. Tool calls and file changes
  cover all Runs.
  A current streak can end today or on the previous date that occurred in the zone.
  A skipped date adds no day and does not break a streak. Hour and weekday counts use
  local starts of the user's Runs, Monday first. Favorite Model ranks by
  token share and favorite Agent by share of the user's Runs. The busiest
  day (earlier date wins ties) and top listed Session have the most user
  Runs. The longest Run is a finished user Run. Missing records and
  favorites are null.
- **usage** ranks all breakdown rows by cost. A Provider key is the Model
  prefix before the first slash. Identity usage has an empty Project key.
  Count an in-window Run once per Model, Provider and request kind used.
  Run counts by Agent, Project and Session cover listed Sessions only.
  A series bucket counts Run starts. A breakdown counts Session addresses
  with in-window requests, so a key can have Runs but no calls in that
  window. Standalone requests have an empty Agent key and null Session id
  and title. Show the top 50 Runs and Sessions by cost and the 50 newest
  requests. Recent calls keep the cost object and failure evidence.
  `retrospective` identifies catalog pricing without a saved price snapshot.
- **runs** counts outcomes by start bucket. Tool call and Model step
  averages by origin and Agent cover all in-window Runs. Agent rows also
  sum Tool time and file changes. Run costs include each selected Run's
  requests whenever made. Overview and Usage also count requests outside
  any indexed Run.
  Duration buckets include finished Runs up to each inclusive edge from
  10 seconds through one hour. A null edge covers longer Runs. Rankings
  by duration, cost and Model steps return up to 25 Runs each. Cancellation
  wait is the median duration of cancelled Runs. Error totals count Session
  error records, separate from failed ledger attempts. Hour-of-day counts
  include all 24 local hours. The previous window supplies outcome counts
  and duration p50/p90 for origin `user`, or null without a comparison.
- **tools** ranks Tools by call count and reports latency p50/p95 from the
  histogram, share of total Tool time and top five rejection codes. Rejections
  by code and Agent use the saved Result's `ok:false`, which need not
  indicate a malfunction. Every canonical dispatch counts. A call without
  a saved Result contributes `unknown`. An unstarted declaration contributes
  nothing. No raw arguments appear.
- **skills** - `SkillsSection` (`skills.py`): one row per current-inventory Skill with origins (several on cross-scope collisions - usage keys on the bare name), offered (the Session's `seen_skills` summary value, windowed by Session `created_at`) vs activated (both carrier parsers, windowed by note time) vs their per-Session intersection, usage rate (`null` only without offer evidence), first/last timestamps, per-Agent activations, and evidence-backed delete/improve candidates separated from Skills without offer data. Deleted Skills drop out. Canonical timestamps compare as strings. Background Sessions are not Skill use: a Session whose recorded `run_kinds` are all unattended (`core.runs.UNATTENDED_RUN_KINDS`, reflection reviews and Librarian passes) adds neither offers nor activations; a Session without recorded kinds counts (`skills.py::counts_as_skill_use`, shared with `skill_package_usage`).
- **extensions** orders owners by name and each owner's groups by most
  recent activity. Only the first 25 groups are returned. Check
  `total_groups` and `groups_truncated` before treating the participant
  selection as complete (`statistics/group-usage.md` -> Extension activity).
- **diagnostics** ranks up to 50 runaway Runs by cost. A Run qualifies at
  100 iterations or 20 times the median positive Run cost. Visible message
  counts include every User record and only Assistant steps with nonblank
  text. Session record counts include every stored role, zero-filled,
  including `history_edit`.

## Diagnostics heuristics

- `_compactions.py` groups checkpoints by Strategy and uses paired Context
  estimates to identify non-shrinking checkpoints. Duration statistics use
  timed checkpoints only. Missing evidence stays null. Intervals count
  saved Chat Model steps since the previous checkpoint, which can predate
  the window. Recurrence means at most two steps. Only the first Chat step
  after a checkpoint and before the next one can supply measured input,
  even after the window. Use the final physical request of that step
  (`last_request_usage`), excluding consumption from earlier attempts.
  It includes new request content and cannot
  measure estimator error. Return the latest 50 checkpoints. Each top
  Session's `reclaim_observations` counts all paired estimates in the
  window, including zero savings, not just those in the recent list.
  `estimated_reclaimed_tokens` sums only those pairs; zero observations
  means unknown savings, not proven zero.
- Cache hit rates rank the worst 20 Sessions with at least two turns with
  Usage and positive total input. Suspected breaks include the 20 largest
  read shortfalls alongside the evaluated and suspected turn counts.
- Failed attempts cover the same calls as `failed_calls`. Use the recorded
  failure class for `failed`, or `unknown` when absent. Use the status
  itself for `cancelled` and `interrupted`. Rank the worst ten hours by
  failures, newer first on ties, with Model, Agent and class breakdowns.
  Rank classes by failure count. Only timed failures enter mean duration.
  Keep the top five Providers, Models and HTTP statuses per class. Status
  keys are strings.
- Suspected cache breaks compare consecutive saved Chat turns using the last physical request of each turn (`last_request_usage` when present). The baseline sums the available measured cache reads and writes from the previous request and is capped at its measured input when available. When both cache counters are missing, the baseline is unknown, and an absent current read skips the comparison. A reported current read below half the baseline is an incident, including a reported zero. Estimated input and output do not supply cache evidence. Independent measured cache counters remain usable. It skips baselines below 2048 tokens, first turns, checkpoint/takeover boundaries, Assistant records without Usage, unidentified Models, Model switches and gaps over 300 seconds. Incidents expose `previous_input_tokens` (null when unmeasured) and `cache_baseline_tokens` and rank by the shortfall from the baseline. Reconcile judges each turn against its predecessor in the whole Session (`_rollups.judged_cache_turns_sql`), including before the report window. Auxiliary requests never enter the judgement.
- `diagnostics.open_runs` counts canonical Run records still `running` from admission. Startup recovery settles Runs a stopped process left running as `interrupted` (`sessions.md`).
- Error attribution proxies to the Model of the latest saved Chat step before the error in its Session (`unknown` when none).

## WebUI requests

`StatisticsView.svelte` asks `statistics.report` per tab for only that tab's sections, with `since` from the selected range (calendar days start at midnight in the zone, 24 hours is rolling; all time sends no `since`) and the Settings time zone as `timezone`: Overview -> `overview` plus a second report of `activity` for its activity hero (all-time except in the measurement period), Costs & tokens -> `usage`, Runs -> `runs`, Tools & skills -> `tools` + `skills`, Extensions -> `extensions`, Diagnostics -> `diagnostics`; Limits asks no report. The Extensions tab shows only when that range's `extensions` section lists an Extension; it is asked after the shown tab settles. The `compactions` place opens Diagnostics. Report cache, panels and presentation: `webui/source-map.md`, `webui/design.md`.

`LimitHistory.svelte` and `RunTable.svelte` share Run status labels and badge variants from `lib/statisticsView.js`. The `running` status is informational and unknown statuses keep their raw label on a neutral badge. Limit history overrides only `cancelled` to show a warning.

The Run filter searches every Model in each loaded Run. Limit history names each interval from its ending snapshot and each trace from its latest point. Window roles (`providers/usage.md`) distinguish traces with the same label and duration. Measurements without a role stay on a separate trace because either role can share that label and duration. A duplicate timestamp on one trace prevents comparisons for that trace throughout the loaded range because individual measurements could belong to either window. Explicit selections stay visible outside the ranked changes. The Unavailable count opens the stored Account errors.

History refreshes skip an outstanding read of the same range. Each successful visible refresh rechecks overlapping Runs, coalescing requests for unchanged bounds. Only those bounds can retain the prior activity and expanded list while reloading. The Run count covers the entire interval and the token subtotal covers only the loaded page. Activity errors have a separate Retry. Deletion covers all stored snapshots, so an empty filtered range does not establish an empty history.

The activity calendar ends on the report's `generated_at` date in the Settings time zone, the same date used for streaks. A listed day can have a charge without Runs or tokens. An absent day has no activity.

The Costs & tokens tab requests the `usage` section with `usage_detail: "summary"`, which skips the recent-call query. Opening its Recent calls disclosure requests only `usage.recent_calls` with `usage_detail: "calls"`. It uses the displayed summary's effective start and measurement selection even across a change of day or hour. The report cache keys those projections independently. Default requests continue to include both.

The Costs & tokens summary sets the HTTP-only `sparse_usage_series: true` option. With at least two empty buckets, `usage.series` contains only buckets with a Model request or Run start, in key order. The accompanying `usage.series_range` gives the first bucket key, the number of real buckets and one empty row without a key. When a date-line change skips a whole local day, `skipped_dates` lists the omitted ISO dates so the chart can advance past them without consuming a bucket. The server derives the range from the same hours and local calendar dates as the dense series. Both forms include a neighboring active date if an offset change around midnight puts in-window activity beyond an endpoint's local date. The chart fills UTC hours or local date keys before calculating its granularity, rollups and table. Unpriced requests, free requests, and Runs without requests keep their rows. A window with no buckets has an empty list and no range, while an entirely inactive bounded window can have an empty list and a range. The default RPC output, the CLI and the Extension Service use the dense series. The option only affects responses that include a Usage series.

## Measurement period

Invalidation revalidates the active Statistics queries and the Extensions tab's availability once, even when the measurement start and cache keys stay the same. The view tracks each report by key so a change of stored preference that leaves the displayed window unchanged triggers no extra request. Each change of the effective Extensions report key also rechecks availability once, sharing any pending request and showing that key's cached availability until the answer arrives. A superseded reply cannot replace the refreshed report. Access loss discards cached and pending reports. If a period report echoes a different start, the cache rejects it and the view re-reads the shared period.

`statistics.period {}` returns `{started_at: canonical UTC timestamp | null}`; `.start {}` stores the server clock, and `.clear {}` removes only that start. These calls run on the Statistics worker pool. The RPC mutations serialize persistence and `resource_changed(kind="statistics")` publication, including caller cancellation; reads use the same mutation lock. The Generation 1 document is `statistics/period.json`; unknown fields survive writes and invalid/unreadable documents cannot be overwritten: every period call, and a report with `period`, then answers `domain_error` naming the document's problem. Missing or null means no active measurement period.

`statistics.report {period: true}` selects the saved start at its exact microsecond and returns it in `measurement_period.started_at`. It cannot combine with `since` or `until`. Without a saved start it reads all time. It has no previous-period comparison. Requests and Runs retain their start-time attribution: a request begun before the start stays outside even if it settles later; new requests in an older Session still count. Session-specific usage and Provider limits are independent of this selection. Other report ranges retain their existing rounding and comparisons.

`ReportContext.aggregate` lazily replaces only a partial first hour with temporary cubes from indexed facts (`_period_aggregates.py`), retaining the maintained cubes for complete hours. The temporary names never shadow index tables and the index reader cleans them up. Cache diagnostics retain the immediate relevant predecessor before the boundary without counting it; every report section uses the same exact start. Tests of exact starts, persistence and shared selection are in `test_statistics_period.py`, `test_statistics_methods.py` and `StatisticsView.test.js`.

The WebUI offers Start new measurement period and Remove start point, displays the start in the Settings time zone, and adds Since restart to its time ranges. A new shared start selects that range on each device when it learns of it. The view reads the preferred range and last seen start together on opening so that another tab's later storage updates cannot hide a new start on Retry. When a read fails, the view shows the error with Retry. `statisticsReportSelection` in `webui/src/lib/statisticsView/query.js` uses All time for both the toolbar and reports if Since restart is unavailable. Other ranges remain selected. Retry preserves a manual range choice if the same start returns. Revisiting re-reads the server, invalidation and reconnect gaps refresh it, and report cache keys include the start so old period results cannot appear in a new period. All time and the other ranges keep the history available. Provider Limits keeps its own controls.

Report RPC validation is strict: bounds require ISO timestamps with explicit offsets, `since` must not exceed `until`, `timezone` is an IANA name (default Settings effective zone), and `sections` is a non-empty list of known section names (default all; duplicates collapse and output keeps section order). Invalid requests return `invalid_request`; `period` must be boolean.
