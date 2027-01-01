# Performance

The server measures its work continuously. Operators can inspect recent activity, compare History Windows across restarts, record a timeline on demand or take a Heap Census.

For manual measurements outside the server, test suites and CI, read `scripts/README-perf.md` first. Verify an optimization with `--compare` against a baseline from the same machine.

## Overview

`core/performance/` owns process-wide duration histograms, gauges and counters. Each domain chooses its own measurement points. Instrumentation must never decide behavior. The process-wide sink is the exception to constructor injection documented in `.vorch/PROJECT.md` -> Conventions.

The Runtime's `PerformanceService` owns the Event Loop monitor, stall watchdog, History Windows, Recordings, their files and retention, process-tree RAM samples, bounded allocation captures, Heap Censuses, saved Diagnoses and the report that ranks findings over stored windows. Inspect them through `performance.*` RPCs (`server/rpc/performance_methods.py`) and `vbot performance` (alias `perf`, `cli/performance_management.py`, `performance_report.py`). The WebUI reports its own `webui.*` measurements to the same sink via `performance.client_report` (`webui/src/lib/clientMetrics.js`). It has no performance view.

## Terms

### Recording
An explicitly started, bounded capture that produces a Perfetto-compatible timeline and summary (`performance/rpc-and-files.md`). Provider wire traces belong to Debug (`debug.md`).

### Track
A group of measurements inside a Recording, rendered as one Perfetto process, such as a Session address or the RPC layer (`performance/metric-catalog.md`).

### Lane
A trace thread within one Track. Its number carries no Run identity (`performance/rpc-and-files.md` -> Trace events).

### History Window
A fixed interval of server measurements retained automatically across restarts (`performance/rpc-and-files.md`). The in-memory snapshot covers only the current process.

### Heap Census
An on-demand count of objects tracked by the cyclic garbage collector, grouped by generation, type and module (`performance/diagnosis.md` -> Heap Census cost). It measures object counts, not bytes.

### Source
The code-defined or configured name behind part of a metric's time, such as the function that read a database or the Model that answered (`performance/metric-catalog.md` -> Sources). Not a metric of its own: it has count, sum and maximum, but no percentiles.

### Diagnosis
What the server saves by itself when its RAM jumps or the Event Loop stalls for long (`performance/diagnosis.md` -> Saved Diagnoses). Files, RPC and code call it `evidence`.

### Slow request
A Model request whose first output came far later than usual for its Model, kept with its timeline in the History Window (`performance/rpc-and-files.md` -> Slow requests). Its full Provider exchange belongs to Debug (`debug.md`).

### Stall
An Event Loop tick overdue by more than the stall threshold, captured with stack samples and timing context (`performance/diagnosis.md` -> Stall capture). Event Loop lag measures the delay of every tick.

## Interfaces

Use the module-level functions in `core.performance` from any thread. Measure at the owning domain's boundary.

- `measure` times a block across awaits, including failures. It records a histogram observation and, with a Track during a Recording, a span named after the metric unless overridden. Use `annotate` to add span arguments and `discard` to drop both the observation and the span.
- `record_span` takes `time.perf_counter()` timestamps. Use `min_span_ms` to leave frequent short waits in the histogram only. A span needs a Track and must start and be reported within one Recording. The process histogram still includes durations spanning Recordings.
- `record_duration` accepts milliseconds. `merge_histogram` incorporates external bucketed measurements without spans. `set_gauge` records a latest value. Use `count` for occurrences, which also create instant events with a Track during recording. Use `session_track` for Session addresses.
- `measure(..., source=...)`, `record_span(..., source=...)` and `record_source` also book the time under a Source. Use one when a metric combines callers that an operator would have to tell apart. The name rules for metrics apply.
- `record_request_wait` reports one Model request's wait for its first output; the sink decides whether it is a Slow request. Chat's `RequestTimeline` (`core/chat/_request_timeline.py`) is its only caller.
- Use `record_process(pid, role)` at local child launch to associate an embedding, MCP or Shell process with its descendants. Supply only the PID and a fixed role. Attribution is best effort and never controls the process. See `performance/diagnosis.md` for scope and costs.
- Keep RPC field names stable for both the CLI and the external load-test harness. See `performance/rpc-and-files.md` for payloads, errors and files.

## Constraints & Gotchas

- Use only code-defined or registry-validated metric names. Ids and counts belong in span arguments, never metric names. Keep prompts, messages, Tool arguments, request paths, credentials and other request or response content out of all names and arguments.
- The sink accepts 1,000 distinct names per kind. Beyond that it drops new names and their trace events and warns once. The `performance.dropped_metrics` gauge has a reserved slot outside this cap. Active Recordings capture its updates and maximum like other gauges. Keep instrumentation out of per-token and per-byte loops.
- Runtime starts monitoring in every startup mode when a running Event Loop exists. A synchronous start without a loop leaves monitoring off. Async file and snapshot work uses the service's own `performance` worker pool.
- Allow only one active Recording per process. Shutdown discards an active capture. Async shutdown drains stops already requested. Run History Windows on only one service per process because closing a window resets shared gauge peaks.

## Import cost

Python loads package initializers even for leaf imports. Keep the CLI's access to choices and bounds independent of the service stack. For when to load heavy dependencies, see `performance/import-cost.md`.

## References

- Changing package exports, startup imports, schema registration cost or first-use loading -> `performance/import-cost.md`
- Changing `performance.*` RPCs, the CLI, Recording or History Window lifecycle, Slow requests, files or trace events -> `performance/rpc-and-files.md`
- Adding, renaming or interpreting a metric, or changing WebUI client measurement -> `performance/metric-catalog.md`
- Diagnosing RAM growth, stalls, Event Loop lag or garbage collection pauses, or changing samplers, the watchdog, GC observer or Heap Census -> `performance/diagnosis.md`
- Changing worker pools whose `worker_pool.*` metrics the catalog lists -> `runtime/workers.md`
