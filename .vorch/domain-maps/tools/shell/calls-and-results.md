# Shell calls and results

Read when changing what the shell Tool accepts, how it launches or refuses a call, its result fields or its output shaping, or the dialects `background_tasks` accepts. The contract is in `tools/shell.md`; wording and its reasons are in `tools/shell/agent-facing-text.md`.

## Accepted spellings

`_shell_dialects.py:normalize_shell_arguments` reads other harnesses' calls.

- Command: `cmd`, `script`, `commands` (one string or a one-item list), argv arrays, and OpenAI `local_shell` `action` objects (an explicit type must be `exec`). A `commands` list with several items fails, since they could be separate commands or the arguments of one.
- An argv array is one invocation, joined into one host command line with each item one argument. On Windows an item is a bare word or a `powershell_literal`, and single-dash words containing a dot are quoted, because PowerShell would split them. A singleton array gets the same quoting.
- An unqualified host-shell `-c`/`-Command` wrapper is unwrapped; an explicit executable path is kept. A wrapper without its script fails before launch. Bash login options stay, so the login shell reads its profiles. POSIX names are case-sensitive.
- `workdir`: `cwd`, `directory`, `working_directory`. `description`: title-like fields.
- `run_in_background`: `mode` (`foreground`, `background` and spellings such as `fg`, `bg`, `async`, `detach`), `background`/`is_background` and a zero yield field (`yieldMs`, `yield_time_ms`, `yield_after`, `background_after_seconds`). Conflicting fields and an unknown `mode` fail.
- No effect, with a note (`NO_EFFECT_FIELDS`): `pty`/`tty`/`interactive` true, `stdin`/`input` with text, a non-zero yield field. False or empty ones are dropped, and so are requests vBot always satisfies or that only shape output (`notify_on_complete`, `login`, `max_output_tokens`, `dangerously_disable_sandbox`).
- Calls asking for another effect fail before running with the fix: `elevated`, escalated sandbox permissions, `require_user_approval: true`, a non-empty `user`.

## Wait

A text with a unit (`"120s"`, `"2 min"`, `"500ms"`) is that duration. `timeout` over 600 is read as 600 and `0` as omitted, both with a note. Only a lone, unitless `timeout` of at least 10,000 that is a whole thousand is read as milliseconds, with a note. `timeout_seconds` and `timeout_ms` always use their named unit; several fields must describe one duration, and a negative one fails. With `run_in_background` or `detached` a valid timeout has no effect and no note. The schema states no maximum, because some Provider adapters reject extra keywords.

## Workdir

- Absolute or relative to `effective_cwd`. Literal whitespace is preserved (`tools/file_state.md` -> Path resolution), so review, Permission Rules and launch use the same directory. Windows workdirs, local and SSH, refuse a trailing space or dot, which Windows would drop.
- A missing directory names similar ones and the fix, a file its directory. The unadvertised `project:<project-id>` runs in that Project's directory (`_workdir.project_workdir`, shared with `terminal`); its failures are `invalid_arguments` with a next step.
- Checks preserve filesystem errors, so an unreadable directory reaches the launch diagnosis instead of being called missing.

## Environment arguments

- `null` and empty values of the optional fields count as omitted, and so does an `env_keys` list of nothing but placeholders (`["none"]`). A placeholder beside a real name stays and is refused.
- `env` (unadvertised) sets plain values. Literals are refused for granted names (case-insensitive on Windows) and for names with a credential segment such as `KEY`, which includes `SSH_KEY_PATH`; such a path can be set inside the command. Only an ungranted count name (`MAX_TOKENS`, not `API_TOKENS`) can hold 1-9 digits: it needs a `MAX`, `MIN`, `COUNT`, `LIMIT` or `NUM` segment and no credential segments other than `TOKENS` or `KEYS`.
- Credentials come only through granted `env_keys` names, resolved server-side. An ungranted name the command inherits passes with a note; an unknown one fails naming the granted keys, and so does, in a restricted Session, a credential that the confined environment withholds.
- An exact self-reference in `env` requests the granted credential or keeps the inherited variable with a note; an absent one fails before launch. A `PATH` that embeds itself fails with directions to extend it in the command. Two sources for one name fail, including case variants on Windows.
- Agent Secrets reach a command only through its environment: `env_keys` takes Secret names and field variables (a whole Secret skips source-confirmed absent optional fields, an explicit field never does), and an `env` value may be exactly one reference. A reference in `command` or inside other `env` text refuses the call (`secrets/agent-secrets.md` -> References and sinks).
- A lone UTF-16 surrogate in an argument or credential value, and a NUL in an environment value, a program argument, a Bash script or an SSH command, refuse the call before launch. Local PowerShell gets its script through stdin and can carry NUL in a string literal.

## Host shell

`host_shell_start` resolves the shell against the fresh environment's `PATH`, off the Event Loop; Cron watch checks use it too.

- Windows: `pwsh -NoProfile -NonInteractive -Command <powershell_bootstrap()>`, the same text for every call, so a warm shell can serve it; command, `workdir` and the call's environment layer travel in the request, so no command-line limit applies. `powershell_executable(search_path)` finds the native executable in the first matching absolute `PATH` directory, checking the live filesystem in order and continuing past inaccessible entries. If none is usable and any check failed, the Tool reports the access problem.
- POSIX: `bash -c <command>` with the complete environment, resolving relative and empty `PATH` entries from the command's `workdir`.

## Start failures

Nothing ran, and the update token is released. 64 unfinished commands fail `command_limit` (retryable). Everything else fails `command_not_started`, not `invalid_arguments`, because the command is right:

- A cancelled Run, closed Session, closed execution group or shutdown names that reason; a removed `workdir` and a missing shell name their fix.
- A shell that cannot start is logged at WARNING and named by its state (`_launch_problem`), never by the operating system's message, which is in the host's language and names no next step. Exhausted resources and unknown errors are retryable; a full disk and denied access are not and say to tell the user. Error groups: `_shell_start_errors.py`.
- On Windows also when the bootstrap ran nothing (`tools/shell/powershell-bootstrap.md` -> Request and receipt).
- SSH output withheld after access was lost has its own code, `command_output_withheld`: the command was submitted.

## Ended results

- `exit_code` only for `exited`; a stopped command has none, because its code is vBot's kill. `exit_code_hex` accompanies a high-bit 32-bit Windows value.
- `failed_programs` (Windows): direct child programs of the shell that exited non-zero before any stop, with a safe selector for Python and Node. Omitted when exactly one failed with the `exit_code` of a command that exited by itself. Never exit 141 of a program directly before `Select-Object -First` without `-Wait`, whose reader stopped on purpose (`counted_failures`), and never a PowerShell job host.
- Normal answers are no failed programs: exit 1 of `rg`, `grep` and `git merge-base --is-ancestor`, exits 1-7 of `robocopy`. `findstr` and `git diff` also exit 1 when they cannot read a file, so theirs counts as an answer only when the output shows no such error and the command sends errors nowhere else.
- `hint`: `tools/shell/failure-hints.md`. After a stop by vBot only the held-output hint.
- Processes left running add `command_id`, `still_running` and `next` with the stop call. Such a command is listed without delivery and names its log file.

## Running results

`output` holds the newest 20 lines within 4,000 characters. `next` says why the call returned, names the log file, says the result arrives as a message, forbids a restart and polling, and names the stop call. It adds at most one explanation of silence:

- Holding pipe stage (`holding_stage`): a stage of the final top-level pipeline that passes nothing on before its input ends (`Select-Object -Last`, including `-Wait` when no leading rows pass; `tail`, `Sort-Object`, `Group-Object`, `Measure-Object`, `wc`, `Out-String` without `-Stream`, `ConvertTo-Json`). `Format-Table -AutoSize` is absent: it holds objects but passes a native program's lines on. Quoted text, nested expressions and earlier statements or chain elements do not count. The log is then neither complete nor live, and after a stop the held lines are lost.
- Possible console input: Windows only, when the wait timed out, nothing was printed, not even a partial line, and the processes were idle over the wait's last 10 seconds. Only that call's result says so.
- Silence for `COMMAND_SILENCE_NOTED_SECONDS` (5 minutes, `CommandReport.silent_seconds`), also in `background_tasks` status.

## Output shaping

- `output` is the whole cleaned output up to 30,000 characters (`SHELL_OUTPUT_CHARS`). Longer output shows the transcript's head, one marker line and the last whole lines in the rest (at least 28,000). If the newline between head and tail is the only character over budget, no marker appears.
- The marker counts omitted lines, characters of cut lines, or both, and names the log file; a running command's marker only counts, since `next` names the file. After a failed log write it says how much the file holds.
- When no output reached vBot, no sentence names the file; after a stop behind a holding stage and after `server_restart` it is not called complete.
- In `code_mode` Python gets the complete clean `output` without a marker (`programmatic_output`): from the transcript, or cleaned by a worker from the acknowledged prefix of the command's log, checked by byte count, SHA-256 digest and EOF state. Unverifiable output fails `output_unavailable`; crossing the bridge limit fails `code_result_too_large` (`tools/execute_code.md`). Direct calls, deliveries, paging and live display keep their limits.
- Live output: Run event `tool_call_output {tool_call_id, command_id, output}` with the newest 40 clean lines, at most every 0.5 s; each replaces the previous one and none is persisted.

## `background_tasks` dialects

Saved-result `pointer` and `fields` use the same syntax and refusals as the connection reader (`extensions/mcp.md` -> Ownership and invariants, Agent-facing text).

`normalize_background_tasks_arguments`:

- `id`: `result_id`, `task_id`, `command_id`, `subagent_id`, `work_id`, `shell_id`, `bash_id`, `process_id`, `proc_id`, `job_id`; `terminal_id`, `session_id` and `agent_id` only when their value has a prefix this Tool reads. Conflicting values fail. A list of one id is that id.
- Actions: `ls`, `all` -> list; `output`, `log`, `logs`, `check`, `get`, `poll`, `show`, `inspect`, `info` -> status; `read` of a command, Sub-Agent, terminal or Session id -> status; `kill`, `cancel`, `terminate`, `end`, `abort`, `halt`, `interrupt` -> stop. An id without an action shows the status with a note that names the stop call; a stop is never guessed.
- `wait`, `await` and `poll_until` fail in the normalizer. The handler refuses message and input actions, since only it knows which Tools the Agent can call: a message names the `subagent` send call with the message, input names `terminal`, each only when callable.
- Fields without effect run with a note: wait fields (`block`, `wait`, `timeout`, `timeout_ms`, `timeout_seconds`) and filter fields (`filter`, `grep`). Every non-empty filter string is a literal pattern, including `false`, `0` and `null`. Empty or disabled wait fields, and those beside `block: false`, get no note.
- JSON Pointers keep keys with trailing spaces or an empty name (`/`). A saved result needs a non-negative integer `offset`, an SSH command its string cursor.
- Harness Tool names mapped to `background_tasks`: `core/tools/model_names.py`.
