# Logging

Cross-cutting policy for what vBot writes to its application logs and at which level, plus the writing pipeline in `core/utils/logging.py`. Reading and displaying log files is the log viewer's job (`logs.md`).

## Overview

Use a per-module `vbot.<domain>` logger. The server's `LogManager` writes daily files in the format the viewer parses (`logs.md`). For output locations, level selection, crash logs and retention, see `logging/pipeline.md`.

Treat a deviation from this policy as a finding. Check an existing line against the purpose below before changing its level or removing it.

## Purpose of INFO

An operator reading the default log must be able to reconstruct which version and mode ran, why processes started and stopped, how work ended, who changed control-plane state and when health degraded or recovered. Preserve that thread when reducing volume.

## Level rules

- **INFO** - one process start line and one stop line with the reason, one terminal outcome per Run, scheduled job firing and update phase, each material control-plane change once after mutation, recovery to healthy and rare events such as schema evolution or a data snapshot. Failures use the levels below even on an outcome line.
- **WARNING** - expected operational failures and degradation: a failed Run, a Provider or Channel that stops working, a scheduled job disabled after failures, an invalid user file that is ignored.
- **ERROR** - unexpected failures (with traceback) and events that risk or cause data loss (automatic restore after corruption, a Channel reply that could not be delivered).
- **DEBUG** - per-step and per-call details, per-attempt retries, per-Tool-call statistics, request and stream traffic, reads, polls, acknowledgements, cache maintenance, Run starts, internal mechanics.
- **Silent** - effective no-ops, appearance and UI-selection changes.

## Conventions

- **Line format:** `<Event in past tense> (key=value key=value)` - stable vBot ids, changed field names (not values), counts, durations. Multi-value fields are comma-separated inside one value. `extra=` is not rendered by the formatter; everything an operator needs goes into the message.
- **One event, one line.** A "started" plus "completed" pair for one short operation is merged into the outcome line; the start moves to DEBUG.
- **Log at the owner.** A mutation logs in the core owner that performs it, so RPC, Tool, command and CLI paths are all covered; when more than one path can cause the change, an `actor=` field (for example `rpc`, `tool`, `command`, `agent=<id>`) says which one did; a single-path owner omits it. The RPC layer does not add a second line.
- **Transitions, not repetitions.** A persistent condition (unreachable server, invalid configuration file, missing include, unsupported SQLite build) logs once when it starts and once when it ends - not on every read, build, poll or attempt. Retry loops log attempts at DEBUG and the final outcome once. Track such conditions with `core/utils/log_conditions.py` (`LoggedConditions`, bounded) rather than a private warn-once set. Events that outsiders can repeat at will, such as refused requests at the server edge, log the first occurrence per reason and then one summary line per interval (`access.md`).
- In tests, check observable behavior such as the exclusion of external ids. Avoid assertions on exact wording (`development/testing.md` -> Assertions and timing).

## Never log

At any level, including DEBUG and exception messages built by vBot:

- credentials, token values, OAuth codes, Provider Account ids; pairing codes, poll secrets and login tickets of the access domain, and request paths beyond their second segment where a capability or ticket can follow (`access.md`);
- Prompt, Skill, Cron, Memory and Workspace file content; Model output; user message text; titles generated from them;
- external conversation, chat, user, thread or Live call ids and platform display names (Channel platforms, Provider-assigned Live call or conversation ids), including ids derived from them. Provider-assigned Tool call ids are correlation ids within a stored Session and may be logged, and so may the id of a paid Provider job whose cost vBot could not record (a video job, `model_tasks/video.md`), since only it lets the charge be traced.

Use the vBot-owned id of the same object instead (`core/utils/ids.py`). Channel-derived Session ids (`ch-<channel id>-<platform part>`, `channels.md`) are the one derived form a line may carry: every Session id is logged as usual, and the pipeline writes the platform part as a pseudonym (`logging/pipeline.md` -> Pseudonymized Session ids). Channel code itself still names only the Channel id and conversation kinds.

asyncio Task names follow the same rules: they appear in asyncio's own log lines (an unretrieved Task exception) and in the `python -m asyncio ps` task listing (`performance/diagnosis.md`), which no formatter pseudonymizes. Long-lived Tasks are named `<purpose>:<vBot-owned id>` (for example `run:<run id>`, `mcp-call:<connection id>:<operation>`); a name never carries a platform id, Channel-derived Session id, resource URI, user content or credential.

## References

- Choosing a log destination or configuring the process log level, changing the formatter, Session-id pseudonymization, retention, third-party or uvicorn routing, console logging (`VBOT_LOG_STDIO`) or crash logging, or diagnosing an end without a stop line -> `logging/pipeline.md`
