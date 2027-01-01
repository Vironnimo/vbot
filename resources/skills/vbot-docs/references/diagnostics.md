# Logs, Debug Traces, Statistics, and Performance

## Server activity and Recall

Use `vbot activity list` to see background operations, their progress and any reported failure or required action. Follow `Next:` (`--cursor` with `next_cursor` in JSON) or add `--all` for every reported operation in one snapshot. Use `vbot recall status` for the server's conversation-search backend, semantic indexing progress and its last error. If the user wants to rebuild the search index, the WebUI offers Rebuild under Settings > Conversation search when a rebuild is available.

## Logs

```bash
vbot log list
vbot log read <daily-log-name> --page-size 20 --level error
```

- Use the file name from `log list`. With `--page-size`, follow `Next:` with both `--before` and `--cursor` to read older entries from the same file. Add `--json` for complete entries on a page. Without paging flags, `log read` prints the newest 100 matches in full, in file order. `--limit N` sets the count. `--query` matches timestamps, levels, logger names, messages and continuation lines without matching case. To read every match, replace the page size or positive limit with `--all` or `--limit 0`.

## Debug traces: raw Provider traffic

For Provider and Model problems.

```bash
vbot debug status
vbot debug probe <provider-id> --connection <provider:connection-id>
vbot debug traces
vbot debug trace <trace-id>
vbot debug clear
```

- `probe`, `traces`, and `trace` need debug mode enabled server-side: `vbot config set debug.enabled true`. `status` and `clear` always work.
- `probe` fetches the provider's models endpoint with the connection's credentials and prints status, duration, and a model preview; the full raw response is stored as a trace and read with `debug trace <trace-id>`.

## Speech debug recordings

Use `vbot debug speech list` to find a recording by timestamp, duration and size on the selected server. Follow `Next:` with `--cursor` to continue after the last recording on the page, or add `--all` to list every retained recording. `vbot debug speech show <recording-id>` gives its metadata and full stored transcript or error. To listen to the original audio, open the recording in the WebUI under Settings > Debug > Speech recognition with Debug mode enabled. To remove all speech debug recordings there, use `vbot debug speech clear --yes`; Provider traces are managed separately.

## Performance: server responsiveness and timelines

For when vBot itself is slow: delayed replies, stalled streams, slow Tool rounds or an unresponsive interface.

```bash
vbot performance report [--hours <hours>] [--compare <version>]
vbot performance evidence [<id>]
vbot performance status
vbot performance history [--hours <hours> | --at <time>] [--metric <name>]...
vbot performance memory
vbot performance allocations start [--max-seconds <seconds>]
vbot performance allocations stop
vbot performance heap [--top <count>]
vbot performance record start [--label <text>] [--max-seconds <seconds>]
vbot performance record stop
vbot performance recordings [--limit <count>]
```

- Start with `report`: it ranks slow operations, Event Loop stalls by cause, Model requests with an unusually slow first output, request storms, queues and RAM growth of the last 24 hours and compares them with the day before. After an update, `--compare <version>` compares with an earlier vBot version.
- A Model request that waits over 10 seconds and over three times the usual for its Model until its first output is kept with the time spent preparing, retrying, sending, waiting for the Provider and, where the Provider shows it, working unseen after the Model started. With debug mode enabled, the report also names its debug trace; `vbot debug trace <trace-id>` shows the full request and response. The server keeps the 20 slowest of each day for 14 days, in addition to the trace limit.
- The server saves a diagnosis by itself when its RAM grows by 500 MB within 10 minutes or it stalls for 2 seconds. `evidence` lists them, and with an id shows what was running and which objects filled the memory.
- Measurement is always on. `status` reports since server start: the slowest operations by p99 and by total time, key gauges (Event Loop utilization, process CPU and memory, active and queued Runs), and recent Event Loop stalls with the code locations that blocked the server.
- `history` shows stored 10-minute summaries of the last 24 hours (`--hours` up to 336), including earlier server processes. Use `--at "2026-09-28 16:40"` for the windows containing that local time. If the time occurs twice, supply its UTC offset, for example `--at "2026-10-25 02:30+01:00"`. Use `--metric <name>` for one value per window. `heap` counts objects in memory by type.
- To examine a specific slowdown, start a recording, let the slow behavior happen, then stop it. `record stop` prints the trace file path and the slowest operations of exactly the recorded window. Only one recording runs at a time; it stops automatically after `--max-seconds`, and `recordings` still lists it. Give the user the trace path: the file opens in https://ui.perfetto.dev, with one track per Session.
- For high RAM use, `memory` shows private RAM by process group. `history` separates samples with active or queued Runs from idle samples.
- To investigate server growth, start `allocations`, reproduce the workload, then run `allocations stop` to compare tracked objects and see which code was active as RAM grew. These samples cannot attribute bytes to individual lines. The capture ends automatically after 60 seconds by default. Use `allocations stop` to read the result.
- Measurements, traces and summaries contain timings, ids and code locations, never message content.

## Statistics: usage from stored Sessions

Reports summarize stored Session activity. Use `vbot statistics period show` to inspect the measurement start shared with the WebUI. `vbot statistics period start` sets it to now and `vbot statistics period clear` removes it. Add `--period` to a report to measure from that start, or across the full history when no start is saved.

For consumption of specific Sessions, use `vbot session usage <session-id>...` with ids from `vbot session list`; the Statistics commands below cover instance-wide time windows.

For Model response speed and waiting time, use `vbot statistics usage`; its Model and Provider rows show rates by measurement basis and first-token median, p95, and average.

For why Model requests fail, use `vbot statistics failures`: it counts failed requests by failure class (such as `rate_limit`, `auth`, `timeout`, `server`) with the average time to failure, HTTP statuses, Providers, and Models, and lists the hours with the most failures.

```bash
vbot statistics overview [--since <iso>] [--until <iso>]
vbot statistics usage    [--since <iso>] [--until <iso>]
vbot statistics runs     [--since <iso>] [--until <iso>]
vbot statistics activity [--since <iso>] [--until <iso>]
vbot statistics extensions [--since <iso>] [--until <iso>]
vbot statistics compactions [--since <iso>] [--until <iso>]
vbot statistics errors   [--since <iso>] [--until <iso>]
vbot statistics failures [--since <iso>] [--until <iso>]
vbot statistics tools    [--since <iso>] [--until <iso>]
vbot statistics skills   [--since <iso>] [--until <iso>]
```

- `--since` and `--until` take ISO timestamps with a UTC offset (e.g. `2026-06-01T00:00:00Z`); the server rounds them down and up to whole hours. Omit both for all time or use `--period` for the shared period.
- `activity` shows active days, streaks and user-initiated Runs, and `extensions` shows activity and usage by Extension. Use `--json` when processing the complete underlying report section in code.
- To find Runs that overlapped a change in Provider usage, use `vbot statistics run-activity --since <start> --until <end>` with the exact timestamps and their UTC offsets. Add `--all` when the task needs every overlapping Run. Token counts describe the whole Run, including work outside that interval.
- Ranked Provider/Model/Run/error/Tool breakdowns show at most the top 20 rows; totals cover the selected window.
- `overview` = totals and activity; `usage` = tokens per provider/model incl. cache figures; `runs` = durations and cancel/failure rates; `compactions` = checkpoints, reclaimed context, and per-Session breakdowns; `errors` = Run errors by kind/provider/model; `failures` = failed Model requests by failure class; `tools` = per-tool call counts and error rates.
- `skills` reports Skill usage for delete/improve decisions: it separates Skills whose recorded offers produced no conversion from Skills with no offer data, then per Skill shows origins, `offered` (Sessions whose catalog recorded it), `activated` (all Sessions that loaded it), `activated_after_offer`, `offer_conversion`, and last activation.

Reading `skills` numbers:

- Judge a Skill by its offers, not its age: many offers and no activation make it a candidate to delete or rework; few offers are too few to judge.
- `offer_conversion` counts only Sessions that both offered and activated the Skill. `0.00` means offers without activation, `-` no offer data. Sessions without offer data can still count toward `activated` but not toward this rate.
- Deleted Skills are not listed; the report covers the current skill inventory only.
