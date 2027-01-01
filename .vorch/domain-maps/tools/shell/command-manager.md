# CommandManager internals

Read when changing how a command process starts, is tracked, read, cleaned, logged, stopped, recovered or delivered. The API contract callers rely on is in `tools/shell.md` -> CommandManager contract.

## Launch

- `launch(owner, argv, *, command, description, cwd, env, origin_run_id, formatter, permissions, execution_owner, on_output, request, warm, not_run_codes)`. With `request` (Windows), `env` is the shell's start environment and the request on its stdin carries the rest. `warm=False` marks an `env` that holds values of the call, so no warm shell serves it. A `PowerShellRequest` carries its own receipt requirement and refusal codes; raw requests can pass `not_run_codes`. They map to `NotRunReason` (`request_unreadable`, `workdir_unavailable`, `language_mode_unavailable`, `guards_unavailable`), which `CommandReport.not_run` names when the shell refused the request or exited before acknowledging it. The runtime counts from the launch's return, so a warm shell's wait does not count.
- The manager checks the directory again before opening a log or starting a process.
- A cancelled caller waits for its shielded launch, then stops the command before the cancellation propagates; only this cleanup uses `finish_despite_cancel` (`runtime/workers.md`). A failed stop keeps the command listed for inspection and retry, without arming a new delivery, although the caller never got its id.
- Agent rename and Session move wait for matching admitted launches before they transfer commands with their delivery ownership.
- Only the foreground progress task owns `on_output`. Release settled tasks from the record, since even a cancelled task's traceback can keep the ToolContext and the entire Run history alive throughout command retention.
- Release the delivery formatter and its captured Permission Boundary once the command finishes and all pending Agent stops settle. A failed Agent stop can still need to submit the result after the last process exits. Retries and Session moves use the formatted body.
- Once the last admitted kill has settled, release the finished process and tree, keeping the final PowerShell error signal for the report. The transcript drops the successfully closed log and its write and close Tasks. A log failure still supplies the loss details.
- `ShellHandoff` owns the foreground wait and the Steer grace timer. The Run's background offer uses a bound method so settling both waits can release the ToolContext without waiting for cyclic garbage collection.

## Transport

- stdout and stderr share one pipe, so their order is kept. stdin is the null device on POSIX and a pipe on Windows, where the null device is a character device that programs take for a console. The launcher writes the request on its own thread and closes the pipe (not inheritable); without a request the pipe has no writer. No PTY exists: `isatty()` is false for all three, and a program that reads stdin gets EOF at once, also in a claimed warm shell.
- Windows creates the shell suspended, with `CREATE_NO_WINDOW` and a new process group, assigns it to a kill-on-close Job Object and then resumes it, so no process escapes in its first instruction. `CREATE_NO_WINDOW` still gives the process a hidden console (`conhost.exe`), which end detection ignores (`tools/shell.md` -> Constraints & Gotchas).
- POSIX starts the shell in a new session through the guarded launch (`tools/os-processes.md`).
- A process that cannot be tracked is killed and counts as not started.
- Process handles stay open until an in-flight kill finished its confirmation, even when the supervisor already saw the exit or the stop's caller was cancelled.

## Warm shell

Windows only (user's design of 2026-10-12, two shells while active by user decision 2026-12-05). A warm shell is only started earlier; it serves exactly one command and exits with it.

- At most `WARM_SHELLS` (2), about 49 MB each. Every launch with a request refills them for the same argv, start environment and tracker, one start at a time. None starts with the Runtime, so the first call of a server is cold.
- They wait in `%SYSTEMROOT%\System32`: it always exists, and users cannot plant a program or library there that the shell would load from its working directory.
- A launch claims the oldest one whose argv, start environment (`CommandEnvironment.base`) and tracker are equal and whose process exists. One still being created stays for a later launch. A launch with another start ends all of them and starts its own; one with `warm=False` leaves them waiting.
- Unclaimed, the newest ends after `WARM_SPARE_IDLE_SECONDS` (60 s) and the last after `WARM_SHELL_IDLE_SECONDS` (10 minutes); all end when the launcher closes. `close()` after its Event Loop closed still kills the ready ones and raises nothing. An exited one, or one that could not start, is passed over with one WARNING per kind.
- It lives in the launcher only: no list, count, limit, status event or scope close includes it.

## Output host

Cleaning costs CPU time in proportion to what a command prints, and on the Event Loop it raised the loop's lag to about 100 ms. Each command's `OutputCleaner` therefore runs on a worker of the manager's `InterpreterHost`: a thread owning a subinterpreter with its own GIL, loaded with only `_command_decoding.py`, `_command_cleaning.py` and `_hosted_objects.py`.

- `CommandOutput.open` reserves capacity from before preparation until the cleaner closes at EOF, cleaning failure or early shutdown, including during log recovery. Sequential commands reuse one worker. Overlapping cleaners can grow the pool up to min(4, half the CPUs, at least 1), and those workers stay warm.
- `prepare()` (through `run_blocking`) returns only once a worker runs or the host is inline or closed, also when its own start failed while another is in flight. Otherwise `open()` would block the Event Loop, or a parallel launch would clean on it for its whole life.
- A worker's start resolves within 30 s (`_WORKER_START_SECONDS`); one that takes longer counts as failed, so it cannot hold every later launch. A failed start stops the host from adding workers. With none started and none starting, the host runs its objects inline on the Event Loop and says so once at WARNING.
- Commands are assigned to workers in turn, and each command's calls stay ordered. The reader takes at most 64 KiB and reads on only once that chunk is logged and cleaned, so a heavy printer delays others by at most one chunk. Terminal screens have their own host.
- `feed` returns only the transcript changes (`OutputUpdate`), which `CommandOutput` applies to its own `OutputLines`, so reads on the Event Loop never wait for a worker.
- When cleaning fails, the reader logs one ERROR and keeps reading, so the command never blocks on a full pipe. The log keeps every byte; that chunk and all later output enter the transcript decoded but not cleaned. Decoding resumes from `OutputUpdate.decoder_state`, so a character split across the failure stays whole.
- `CommandManager(output_host=...)` owns the default host and closes it after the queued work. A host closed during a launch refuses it (`CommandNotStartedError`). Errors of a hosted call arrive as `RuntimeError` with the message only. Tests use `InterpreterHost.in_process()`.

## Output cleaning

Rules: module docstring of `_command_cleaning.py`. Only the transcript is cleaned.

- Decoding is incremental and shared with `read` (`CommandOutputDecoder`): byte order marks or clear unmarked Latin runs select UTF-16; otherwise UTF-8. On Windows with a single-byte ANSI code page (874, 1250-1258), invalid UTF-8 bytes are read in that code page; elsewhere they become U+FFFD. `CommandTranscript.inferred_encoding` records the inference, survives checkpoints and recovery, and is reported only when used.
- Escape sequences are removed with bounded parsing, so an unterminated one cannot hide output. A lone ESC shows as `\x1b`. C1 code points U+0080-U+009F are removed one by one and start no sequence: UTF-8 text decoded as Latin-1 otherwise lost the rest of its line.
- `\r` returns to the line's start and later characters overwrite only what they reach; backspace erases at the end of a line; CSI K and 2K are applied. Other C0 controls and DEL are removed, tabs stay.
- The transcript is bounded: `head` is the first whole lines within 2,000 characters (`COMMAND_HEAD_CHARS`), `tail` the last ones within 30,000 (`COMMAND_TAIL_CHARS`), with `total_lines` and the computed `omitted_lines`. A first line that is too long keeps its start (`head_cut`), a last line its end (`tail_cut`). A line in progress over 60,000 characters keeps its first and last 30,000, so backspaces can make it whole again.

## Log file

A private file in Storage's temp category `commands` (kept 72 h after the command finished, mode 0600 on POSIX). `CommandLog` appends each chunk unchanged, before it is cleaned, through the command's own I/O worker (user requirement 3 of 2026-10-13). The same worker closes the descriptor and finishes the temporary-file lease after the last admitted write. The supervisor and async shutdown await the same release. Recovery closes readers off the Event Loop after any admitted open or read settles.

A failed write logs one WARNING and ends the writing; `report().log_loss` says how many bytes the file holds and why, and `log_path` stays named unless the file is empty. A lost log never undoes the command, so repeat advice is always conditional on its effects. Without temporary-file storage there is no log file.

## When a command ends

A command ends when its shell exited and every process it left running ended or went quiet: no output, no new process and at most 0.15 s of CPU time for 2 s (`IDLE_CPU_SECONDS`, `COMMAND_LEFTOVER_QUIET_SECONDS`). Reason: PowerShell does not wait for a GUI-subsystem program, which prints its answer after the shell exited; ending at the shell's exit returned empty output. A quiet server therefore ends the command within about 3 s and is reported as still running.

- Output being written or cleaned delays the end. After all tracked processes exited, the reader drains the pipe; after `COMMAND_DRAIN_SECONDS` (1 s) it closes a pipe that a writer outside the tree holds open and flags the capture as possibly incomplete. A failed read closes the read end at once, so writers cannot block on it.
- When the process tree cannot be read at the shell's exit, the exit code is kept and the command counts as running until a poll can read the tree.
- If supervision fails before a result, vBot stops the tree, drains the output and marks the capture as possibly incomplete. The result keeps an earlier stop reason or records `supervisor_error` with an unknown exit code. An unconfirmed kill leaves the command tracked and stoppable. Checkpoints preserve the reason and the warning.
- An end caused outside vBot, such as `taskkill /T`, is an ordinary end.
- `wait(check_idle=True)` samples the processes over its last 10 seconds (`COMMAND_IDLE_WINDOW_SECONDS`) with the same quiet test; only the shell Tool on Windows asks for it. Nothing else follows the tree while the shell runs.

> User decision 2026-11-02: incidental Windows helpers are disposable and must not keep an otherwise finished command listed as background work.

If only recognized helpers remain after the shell's exit, the manager terminates the Job and confirms the kill; exit code and outcome stay, and these exits are no failed programs. Only `vctip.exe` counts, and only when its full image path matches `VC/Tools/MSVC/<version>/bin/Host<architecture>/<architecture>/vctip.exe`; a basename match or an unreadable identity is ordinary work. Any other child prevents the cleanup. A refused or unconfirmed one logs a warning, leaves the helpers visible and stoppable, and is not retried in a loop. The Job member query returns the complete list or fails, so a partial list never authorizes a cleanup.

## Stop

- Windows terminates the Job. POSIX sends SIGINT to the process group and kills after `COMMAND_STOP_GRACE_SECONDS` (3 s). A kill must be confirmed within 5 s (`process_tree.py`), otherwise `CommandStopError` names the survivors, and the command stays live and listed for a later stop.
- The first reason wins and fixes the outcome; `stop_with_outcome` also says whether this request won, so a stop is attributed to its caller only then. A stop after the end kills the leftovers and keeps the outcome.
- Every stop fixes the count of failed child exits before its interrupt or kill, so exits the kill causes never count as the command's failures.
- A stop that sent no kill (refused by the operating system, or cancelled or failed before it) gives its reason back, unless the interrupt already ended the command: the command runs on as if not stopped and delivers its own end. A `scope` stop's withdrawal of the delivery stays.
- A stop whose kill was sent keeps its reason, also when the kill is unconfirmed (`KillNotConfirmedError`, `CommandStopError.kill_sent`) or the caller was cancelled: a later end is the kill's and reads `stopped`.
- An `agent` stop suppresses delivery while any Agent stop can still show the result or once one did. If all failed or were cancelled after sending the kill or after the command ended on interrupt, deliver the result once.

## Shutdown

- `shutdown()` (Runtime step `commands`, before Trigger delivery closes) refuses new launches, closes the launcher and stops every unfinished command with reason `shutdown`; background ones submit their stopped result. It raises `CommandStopError` after trying all of them.
- `aclose()` (step `command_processes`) waits for launches in progress, kills the rest in parallel off the Event Loop, awaits their tasks, closes its output host and withdraws undelivered results. A command whose kill was not confirmed is released all the same and its survivors logged at WARNING, so Runtime stop never waits for them. `close()` is the blocking fallback without an Event Loop. Both raise `CommandManagerError` naming unconfirmed kills.
- `start()` runs the sweeper that forgets a command 30 minutes after its last process ended (`COMMAND_RETENTION_SECONDS`).

## Delivery, checkpoints and recovery

`_command_checkpoint.py` over the Session-owned table `session_background_commands`.

- The shell waits for the background checkpoint before it returns. If saving fails, the result still names the started command with its state, and warns that the completion notification is not guaranteed. A failed write blocks only that command's handoff or delivery until its next successful checkpoint.
- A failed checkpoint write or delivery is retried with the same notice id and Session generation, backing off from 1 to 60 seconds; it writes a fresh checkpoint and looks for the saved result before it resubmits.
- Startup reserves the checkpoint ids before recovering logs. Ended reports are restored without reopening old PIDs. Nothing runs again.
- A command that had not ended is rebuilt from its raw log (`read_log` streams through the live cleaner, using the first 256 KiB and last 4 MiB alone for cleaning larger logs only when byte counting is reliable and both windows retain whole boundaries) and reports `stopped` (`server_restart`) with an unknown outcome and a minimum duration, from its start to the log's last write or its last saved elapsed time. An unavailable or partial log leaves the saved transcript, marked as possibly incomplete. Without both the output and the duration, an Agent ran everything again.
- Each checkpoint stores the Session's Permission Boundary as `permission_ceiling` (null for full access). A delivery formatted after a restart rebuilds a ceiling-only boundary from it, so its hint names only paths that Session may read, and none when the ceiling is unreadable.
- Before a replay, recovery looks for the exact saved body in the Session's Notes. A body that needs the output warning or processes from before the restart is rebuilt and checkpointed before the handoff.
- Live delivery and checkpoint replay both submit the original Run id and Session generation. Completion delivery uses this pair to recover the Automation source before waking an idle Session (`automation/completion-delivery.md`).
- A command of an Extension's old execution epoch persists its outcome Note and an atomic receipt (`append_notes_once`), without waking a Run or reviving its group. A deleted or archived Session generation receives nothing. The generation captured before the process launch follows moves and cannot rebind to a replacement Session at the same address.
- The Session foreign key cascades deletion, and forks do not inherit commands. Scope close and a persisted Tool acknowledgement withdraw recovered deliveries. A pending checkpoint never expires before its delivery; settled ones keep their 30-minute expiry across restarts.
- A foreground call interrupted by vBot's stop keeps the generic `result_unavailable` failure.
- When a command moves with its Session, a result submitted to the old Session and not yet claimed is withdrawn there and submitted with the same body to the new one. The command side never cancels a claimed delivery; it awaits it through `asyncio.shield`.
- Scope closes flush only the checkpoints of the affected commands. A delivery waiting for its checkpoint records its withdrawal address only when it submits, so a move during the save cannot tie it to the old Session.
