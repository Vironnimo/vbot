# Shell Tool (`bash` / `powershell`) and `background_tasks`

Runs one host shell command per call, in a new process without input or terminal, returns its clean output with an honest outcome, and lets a command that runs longer continue in the background; `background_tasks` lists, checks and stops the caller's background commands and Sub-Agents.

## Boundary

> User requirement (stated repeatedly; recorded 2026-10-11): The shell Tool (`powershell` on Windows, `bash` elsewhere) runs one-shot commands, like Claude Code's Bash tool. A command never receives input and runs without a terminal, so a program that asks for input fails at once instead of waiting. A command that runs long, a server included, continues in the background and delivers its result when it ends. The Agent lists, checks and stops its background commands with `background_tasks`, which never waits for output and never gives input. Nothing gives a command input or turns it into a terminal; programs that need input or a terminal run only through the terminal Tool. Changing this boundary needs the user's explicit approval, also in a rebuild.

> User decision 2026-12-18: An explicit `detached: true` is the exception to managed command lifetime and output capture. Use it for an app or server launched for the user. A test server for the Agent's own work stays managed with `run_in_background`. See Detached launch.

User decisions of 2026-10-11, in order:
1. The shell Tool keeps its names: `powershell` on Windows (PowerShell 7 as today), `bash` elsewhere. No waiting for output lines anywhere; no `process` Tool under that name.
2. `timeout` is how long the call waits: omitted 120 seconds, at most 600. When it passes, the command is not stopped but moves to the background, and the result tells the Agent it runs longer than expected, so it can let it run or stop it. No timer stops a command.
3. A small companion Tool with actions `list`, `status` and a stop action, so the Agent can see and stop its background commands. No wait, no input.
4. A Parent Agent sees the background commands and terminals of its Sub-Agents (all depths) in `background_tasks list` and `terminal list`, each marked with the Sub-Agent it belongs to, and can check and stop those commands. Every result about a background command names the file that holds its complete output, so the Agent can read it directly.
5. The companion is `background_tasks` with `list`, `status`, `stop` and one `id` field, for background shell commands and Sub-Agents alike (as Claude Code's `TaskOutput`/`TaskStop` cover shells and agents). `subagent` keeps only `run` and `send`; its `list` and `cancel` move to `background_tasks`. No `type` parameter: the id's prefix (`cmd_`, `sub_`) tells the kinds apart, and list rows carry `type`.

> User requirements of 2026-10-13 (stated emphatically):
> 1. The shell Tool runs the Agent's command exactly as written: vBot does not change what the command does or prints. The Windows bootstrap keeps only UTF-8 console encoding, English UI culture (PowerShell's own messages in English; the user's culture for numbers and dates stays untouched), plain-text rendering, a 200-column host buffer, and the real exit code of the last native program. vBot never adds shims or rewrites of its own: no `head`/`tail`/`wc` emulation, no `/dev/null` rewrite, no number-culture change, no private formatter.
> 2. vBot's own remarks never appear inside `output`; they go into separate result fields (`hint`, `next`, `notes`).
> 3. The log file holds exactly the bytes the shell wrote: raw, stdout and stderr together.
> 4. The `output` of an ended command is the cleaned text (escape sequences removed, `\r` and backspace applied as a terminal would), whole up to 30,000 characters; longer output shows its first lines within 2,000 characters, one marker line naming the raw log, and its last lines in the rest (at least 28,000).

> User decision of 2026-10-29, after a coder Agent's `$home = '<folder>'; Remove-Item -Recurse -Force $home` deleted most of the user's profile and the live data directory (PowerShell refused the assignment only where it ran and went on with the real `$HOME`): a Windows command that assigns a read-only or constant PowerShell variable runs nothing and fails like a syntax error (`tools/shell/powershell-bootstrap.md` -> Parsing). The user agreed that this refusal keeps requirement 1, as the syntax-error check does. Chosen over `$ErrorActionPreference = 'Stop'` for every command (would break requirement 1 and change commands that go on usefully after an error: 27 to 95 of 7,439 calls since 2026-10-15), protected locations for full-access Agents (requirement 7 of `permissions.md` rules them out, and the command check reads an assigned `$home` as unknown) and a description sentence (paid on every request for a mistake seen once).

> User decision of 2026-11-16 amends requirements 1 and 2 of 2026-10-13 and the full-access decision in `permissions.md`: Windows one-shot commands also refuse never-assigned variables before execution, and guard destructive root targets, explicit empty paths and failed directory changes during execution (PowerShell bootstrap -> Guards). These mistake guards also apply with full access. Guarded cmdlets report their refusal in the shell's error output; recovery advice stays in `hint`. Ordinary command text, native output and unrelated error handling stay unchanged. This replaces the earlier decision against protected folders for full-access shell commands, without introducing Permission Rules for those Agents.

> User decision 2026-12-20 extends the Windows mistake guards to unhandled
> errors from `Set-Content`, `Out-File`, file redirection and `Copy-Item`. The
> shell stops the script by default. No error-triggered background handoff.

## SSH working directories

An SSH working directory routes the Session's shell and Project watch commands through OpenSSH (`computers/ssh.md`).

- The remote account supplies environment, cwd and executable lookup. vBot invokes only the local SSH client, in the server account's home and without the server's command environment, so server credentials stay on the server. `CommandManager` owns the client process and the retained output.
- A Windows target runs PowerShell 7 when installed, else Windows PowerShell 5.1, with the same guards loaded in the command process; only its selector disables module discovery while it looks for `pwsh.exe`. A POSIX target runs Bash. Session and Project setup run the same launcher and check its guarded `Remove-Item` before they bind a Windows directory; a host policy that refuses the bootstrap fails setup.
- The Windows bootstrap emits its per-request receipt before user output, so a POSIX server recognizes a confirmed refusal despite eight-bit exit codes. Only complete request-specific control frames are removed; a startup banner streams through intact.
- No command is replayed on disconnect. Exit 255 cannot confirm the remote outcome, and a requested stop names who closed the connection.
- The selected host and the current unrestricted Session access gate foreground output, `background_tasks` and deliveries. Access revoked after launch withholds output and keeps the fact that the command was submitted (`command_output_withheld`).
- Results name no server-side path. With `background_tasks` callable they offer transcript pages through `status` with `offset` and `limit` (the line and continuation conventions of `read`).
- `workdir` resolves the remote `~` over SFTP before review or launch. Checkpoints store the target-native path with forward slashes and keep literal POSIX backslashes.
- Authority failures log command id, stage and error type; expected refusals and repeated failures stay at DEBUG.

## Ownership

Source paths are under `core/tools/`.

| Module | Owns |
|---|---|
| `shell.py` | Prepare and launch a host or SSH command, register the Tool |
| `_shell_authorization.py`, `_shell_handoff.py` | Check Permission Rules, review and Secret sources before launch. After launch, wait or hand off to the background and keep grants alive until the process tree ends |
| `_shell_definition.py`, `_ssh_process_definitions.py` | Definition and granted-credential prompt; the process Tool family for SSH Sessions |
| `_shell_dialects.py`, `_shell_env_arguments.py`, `_shell_arguments.py` | Normalize spellings and timeouts, validate environment sources, then check the typed call using `_workdir.py` for shared `project:<id>` resolution |
| `_shell_launch.py`, `_shell_start_errors.py` | Local and SSH launch preparation; launch failure texts |
| `_shell_results.py`, `_shell_output.py`, `_shell_status.py` | Render a `CommandReport` for both Tools and deliveries, bound output and report lost logs, reconstruct status from persisted results and deliveries |
| `_shell_call_result.py`, `_shell_display.py` | Handoff checkpoint, immediate result and user-visible details |
| `shell_hints.py`, `_shell_hint_*.py` | The one failure `hint` |
| `_powershell.py`, `_powershell_runner.ps1`, `_powershell_host.cs`, `_powershell_host.py` | Windows bootstrap and request; runner; console host, variable checks and guarded cmdlets; compiled-assembly cache |
| `shell_environment.py`, `update_handoff.py` | Environment of every shell vBot starts, Terminals included; the `vbot update` token (`cli/application.md`) |
| `command_manager.py` | `CommandManager`: command processes from launch until they are forgotten |
| `_command_start.py`, `_command_launch.py`, `_command_detached.py` | Admitted startup and cancelled launches; pipes, containment, warm shells; detached launches |
| `_command_record.py`, `_command_types.py` | One command: end detection, stop, background state; values, limits, errors, the `CompletionSink` contract |
| `_command_decoding.py`, `_command_cleaning.py`, `_command_output.py` | Decoding (shared with `read`); clean bounded lines, off the Event Loop; transcript, raw log file, its recovery read |
| `_command_delivery.py`, `_command_checkpoint.py` | Live completion delivery; durable state and restart delivery |
| `_interpreter_host.py`, `_hosted_objects.py` | Subinterpreter workers for command output and Terminal screens |
| `background_tasks.py`, `_background_tasks_arguments.py` | Schema, dialects, action dispatch and combined list |
| `_background_groups.py`, `_background_subagents.py`, `_background_commands.py` | Check Extension callbacks, project the Runtime's `SubAgentTree` (`subagents.md`) and handle command actions through `CommandManager` |
| `process_tree.py` | Process-tree liveness, CPU time, child exit codes and kill, shared with Terminals |

Agent-facing wording stays in the Tools, not in `CommandManager`. The terminal domain (`tools/terminal.md`) holds no command code, and `terminal` refuses `cmd_` ids. Add follow-up capabilities for commands to `CommandManager` and `background_tasks`, never to the terminal subsystem.

## Terms

### Background command
A shell command that runs on after the call that started it returned: started in the background, still running when the wait passed, moved there by the user or a Steer, or ended while processes it started still run. Not a foreground command, not a Terminal Session, and not every background task: `background_tasks` also covers Sub-Agents.

### Command end
The moment a command counts as finished: its shell exited and every process it left running ended or went quiet (CommandManager contract -> When a command ends). Not the shell's exit alone.

### Warm shell
On Windows, a `pwsh` started before a call needs it, so the call need not wait for PowerShell's start; it serves exactly one command and exits with it (`tools/shell/command-manager.md` -> Warm shell). Not a reused shell and not a command: no list, count or limit of commands includes it.

## Shell Tool interfaces

- **Name and registration:** registry name `bash` (`SHELL_TOOL_NAME`); the Model sees `powershell` on Windows and `bash` elsewhere (`SHELL_MODEL_NAME`, `tools.md` -> Model Tool names). `register_shell_tool` takes the owners it needs as arguments (credentials, handoffs, Projects, Scratch, Sub-Agent tree, command checker, Shell review, protected folders); Runtime bootstrap passes them. Family `execution`. It announces changes to its description and `parameters.detached` to open Sessions, and declares the dynamic `tool:bash` Prompt Block `## Shell Environment Access`, empty without permanent Agent env grants.
- **Schema:** one open flat object requiring `command`, with `description`, `workdir`, `timeout`, `run_in_background`, `detached` and `env_keys`. `timeout_ms`, `env` and `mode` are accepted but unadvertised.
- **Definition:** it names no other Tool, so it is the same for every Tool set, and leaves the handling of a long command to the results. On Windows it names the user's regional format with an example number and date where that is not en-US or invariant (`powershell_culture`, read once per process, so the definition stays the same for the Provider's cache; user decision 2026-10-13). Sub-Agents get the same definition and behavior (user decision 2026-10-05).
- **Tool names in texts:** `background_tasks` and `terminal` only when the Agent can call them (`ToolContext.can_call`, which includes an unloaded On-demand Tool), any other Tool only when it is offered.
- **Command:** one string, possibly several lines. Other harnesses' shapes are read leniently, but a call whose meaning is ambiguous or that asks for another effect fails before anything runs, and a field that cannot have an effect gives a note.
- **Workdir:** absolute, or relative to `effective_cwd`. Review, Permission Rules and launch must use the same named directory, literal whitespace included. Failures name a next step.
- **Wait:** `timeout` seconds, default 120 (`SHELL_DEFAULT_WAIT_SECONDS`), at most 600 (`SHELL_MAX_WAIT_SECONDS`). No timer ever stops a command (user decision 2).
- **Credentials:** only through granted `env_keys` names or Agent Secret references, resolved server-side and put only into the command's environment; never into the command line, a log or an error. `env` refuses literals for granted or credential-like names.
- **Start failures** say that nothing ran and offer a retry only where one can succeed.
- **Results:** `ok: true` for every started command, also for a non-zero exit. Fields in this order, omitted when empty:
  - ended: `status` (`exited` | `stopped`), `exit_code`, `powershell_error`, `exit_code_hex`, `stopped_because`, `output`, `failed_programs` (Windows), `hint`, and for processes left running `command_id`, `still_running` and `next`. A stopped command has no exit code.
  - running: `status: "running"`, `command_id`, `output` (newest 20 lines), `next`.
  - `notes`: how the call was read leniently, and recovery or decoding warnings.
- **Output:** `output` holds only the command's cleaned output, whole up to 30,000 characters, else its head, one marker line and its tail. In `code_mode` Python gets all of it without a marker, or a failure.
- **Display:** the row shows the description or the command. Shell and `background_tasks` details share output and notices (background, survivors, stop or start failure with reason, exit code, one notice for an error PowerShell emitted, failed programs, hints, notes), and read the call's argument dialect even when another argument is invalid.

Spellings, limits, `env` rules, start failure codes, field conditions and output shaping: `tools/shell/calls-and-results.md`.

## Detached launch

- `detached: true` (alias `detach`) selects an independent local launch. Only this explicit flag releases lifetime control; `mode` values such as `detach` still select a managed command. It conflicts with `run_in_background`, foreground mode and a completion notification. SSH definitions omit it, and SSH calls refuse it.
- The same command, directory, Permission Rules, review, Agent Secret checks and guards apply. It gets no Scratch temporary folders and no update handoff token. Temporary mailbox files and a restricted CLI grant need a managed lifetime, so those calls refuse detachment before consuming Secrets.
- `CommandManager.launch_detached` counts the launch against admission limits, but creates no command id, log, checkpoint, delivery or `background_tasks` entry. Stop all, Session closure and shutdown leave the program running. Its output goes to the null device unless redirected.
- `_command_detached.py` uses the updater's OS lifetime primitives (`tools/os-processes.md`). Windows creates a fresh PowerShell outside the server Job, with a non-killing observer Job that sees the programs started. Linux runs `_detached_posix.py` outside the server's systemd unit, which starts Bash in a new session without the guardian; only Bash gets the requested cwd and environment.
- The result confirms startup, not readiness: the launcher watches for an immediate exit for 750 ms. `status: detached` names the PID of the single observed Windows program, else the shell's. An immediate shell exit returns `exited` with `shell_pid` and code, unless a successful launcher left a single program. A lost confirmation yields the non-retryable `command_start_unknown`.

## Execution lifecycle

Managed calls only.

1. `_parse_call` prepares workdir, wait, env, credentials and notes on the bounded Tool worker pool; filesystem and `PATH` lookups stay off the Event Loop. Command and start directory are checked together before directory status, so a hard refusal wins over any approval.
2. Restricted Session: the Permission Rules check runs before any Agent Secret is resolved or consumed and before the handoff token exists. A refusal (`permission_denied`) starts nothing.
3. A call that may run a vBot update gets an update handoff token, claimable until the command's processes end.
4. One worker builds the fresh environment, the argv and, on Windows, the request. Agent Secrets are resolved without consumption; after final validation and a renewed permission check their original revisions are consumed atomically, immediately before launch. Earlier refusals keep one-time Secrets; a launch failure afterwards asks for fresh ones. Report and checkpoint record only whether one was spent, so a later bootstrap refusal says the same after a restart.
5. `CommandManager.launch` starts the command. `run_in_background` returns the running result at once; otherwise the call waits until the command ended or the wait passed. Time in which the CLI waits for a review does not count.
6. The user or a pending Steer can move the command to the background earlier (`registry-dispatch.md` -> ToolContext). A Steer moves it no sooner than 2 seconds after its start (`_STEERING_GRACE_SECONDS`), and only if it is still pending then: of 101 commands a Steer moved, 91 had run less than 200 ms, and each needless move costs a delivery message. The user's move is immediate. A Steer does not move a call with a restricted vBot CLI grant, which can still ask for approval in the active Run, nor a programmatic call. The callback registers the delivery before it accepts a move, so a Cancel right after leaves the command running.
7. Ended without processes -> ended result. Ended with processes still running -> `to_background(deliver=False)` and the ended result with `still_running`. Still running -> `to_background(deliver=True)` and the running result.

## Permission Rules

Checked in `ShellAuthorization.check_permissions` with the Runtime's one `CommandChecker` (`permissions.md` -> Command checks).

- The check covers the command as text of the host shell, its start directory and the confined environment without credential or Secret values; those count as unknown. Foreground, background and detached calls are checked alike, before launch. Without a checker a restricted Session cannot run commands. A full-access call skips the check, the confined environment and the analyzer.
- Missing access is requested once for the complete prepared command; hard refusals do not ask.
- `env` and `env_keys` refuse execution-controlling names (startup hooks, loader variables, `PATH`, Git configuration overrides, on Windows `PATHEXT` and `COMSPEC`), also through Secret references and generated Secret field names. Opaque overrides of analysis inputs such as `HOME` and `PYTHONPATH` are refused.
- Shell review: an optional `review_shell` callback, injected at registration, sees the parsed command, shell, cwd, public environment, granted credential names and Secret field references after the check, before Secret resolution and launch. False returns `command_not_approved`. In a Run nobody approves in, the refusal says so (user decision 2026-12-05).
- After a review, approval or credential lookup the launch worker reads the login environment again; changed analysis inputs trigger a fresh parse. Rules, path identities and CLI eligibility are checked after review and at launch.
- A restricted Agent with effective access to the bundled `vbot-docs` Skill (not a same-named one) can run `vbot`, which then invokes the running version's CLI. Allowed around it: literal arguments, literal file redirections and pipelines between direct `vbot` commands. Other programs need separate calls, so they do not inherit the grant. The CLI checks host-file operands against the path rules and `vbot skill install` sources, redirects included, against the web rules. Changes to Agent access need one-time approval (`permissions/approvals.md`). Full-access Agents use the CLI whatever their Skills.
- A literal PowerShell redirection to `/dev/null` fails with its syntax hint before the access decision.
- Hints name only paths the Session may read, also in a delivery recovered after a restart.

## CommandManager contract

- `launch(owner, argv, ...) -> CommandHandle`: a `cmd_` id and the shell's PID. Refuses with `CommandNotStartedError` (origin Run cancelled, Session or execution group closed, vBot shutting down), `CommandCapacityError` (retryable, 64 unfinished commands server-wide, `COMMAND_MAX_LIVE`, independent of the Terminal limits) and `CommandLaunchError`. A cancelled caller stops its command.
- `wait(id, *, seconds, check_idle=False) -> "ended" | "deadline" | "idle"`: event-driven; cancelling it changes nothing. `wait_finished(id)`: every process ended.
- `to_background(id, *, deliver)`: lists the command and, with `deliver`, arms its delivery; one that already ended delivers nothing.
- `stop(id, reason) -> CommandReport`, `stop_with_outcome`: stop the whole tree. The first reason wins; an unconfirmed kill raises `CommandStopError` naming the survivors, and the command stays listed. Reasons: `agent` (its own Agent), `parent` (an ancestor Session's Agent), `user`, `run_cancelled`, `shutdown`, `scope` (Stop all, a Sub-Agent stop, removal of Session, Agent or Project, an Extension group's close).
- Reads: `report`, `latest_output` (at most 200 lines), `status` (`running` | `completed` | `failed` | `stopped`; None for an unknown or foreground command), `commands(owners)` (background only, newest first). Any caller finds a command by id alone, so the caller decides which Sessions it may act for.
- `acknowledge(id)`: a persisted Tool result showed the end, so a delivery not yet claimed is withdrawn.
- Scopes: `cancel_run` stops only the Run's commands still inside their call and refuses new ones, `release_run` forgets that marker; `close_scope`, `close_agent_scope`, `close_project_scope` and `close_execution_group` stop with reason `scope` and log an unconfirmed kill instead of raising; `transfer_scope` and `transfer_agent_scope` move commands and their deliveries. `has_execution_work` serves Extension execution groups.
- `add_changed_callback(callback)`: the id of a background command when its status, its remaining processes or only `pending_wakes` may have changed.
- `pending_wakes(owner)` (`activity.md`): background commands that will still wake that Session by themselves. `pending_wake_ids` names them.
- `busy_addresses()`: Sessions with pending launches or unfinished commands, for Scratch retention.
- `shutdown()` stops everything and lets background commands submit their stopped result; `aclose()` kills the rest and never waits for a process that will not die. A command is forgotten 30 minutes after its last process ended; its log file stays 72 h.

Transport, warm shells, output host, cleaning, stop, recovery: `tools/shell/command-manager.md`.

### When a command ends

A command ends when its shell exited and every process it left running ended or went quiet (no output, no new process, almost no CPU time for 2 s), because PowerShell does not wait for a GUI-subsystem program, which prints its answer after the shell exited. A quiet server therefore ends its command within about 3 s and is reported as still running. An unreadable process tree keeps the command running.

### Log file

The raw bytes the shell wrote, in Storage's temp category `commands` (user requirement 3 of 2026-10-13). Every result about a background command names it: running and leftover results, `background_tasks` rows, status and stop, and the delivery. Never where it would mislead: not for a command the shell ran nothing of or whose output never reached vBot, not called complete after a stop behind a holding pipe stage, and after a failed write with how much it holds. An ended command without leftovers names it only when its output was cut.

### Deliveries (D7)

- One delivery per command that outlived its call, when it ends, through `TriggerService.submit_completion` with notice id `command:<id>`. It joins the Session's active Run at its next request or starts one, also in Sub-Agent Sessions at every depth (user decision 2026-10-05), and survives a restart.
- Delivered: an end on its own, a kill from outside vBot, `user`, `parent` (to the command's own Session, whose Agent did not see the stop) and `shutdown`.
- Suppress delivery while the command's own Agent is stopping it or a stop call already showed the result. If all attempts fail or are cancelled after sending a kill or after an interrupt ends the command, deliver the result once.
- Also suppress delivery for a `scope` stop, an end that a persisted `background_tasks` result of the owning Session already showed, and a command that ended in its call. A withdrawal works only until TriggerService claims the delivery (`automation/completion-delivery.md`).
- Run cancel stops only commands still inside their call; background commands keep running and deliver.
- The delivery names Tools from a snapshot taken at the call (`delivery_names`), since it outlives the call.
- Source and output stand in separate code fences, each longer than any backtick run in its content, labels on one line and other metadata with indented continuation lines. So no command text or output can pass for a section marker or the status line of another delivery. Text after a legacy unframed `Command:` or `Output:` establishes no further status, except after `Output: (none)`.

## `background_tasks`

- **Registration:** family `execution`, `catalog_visible=False`, `activation: follows` with `activation_source=("bash", "subagent")` plus groups with a `background_tasks` callback. It follows any active source, also in fixed Tool sets; exact selections and denials still apply (`tools.md` -> Policy resolution). Not always loaded: results name its exact calls, which work without loading.
- **Schema:** `action` (`list` | `status` | `read` | `stop`) and `id`. Saved results also take `pointer`, zero-based `offset`, `limit` and `fields`; SSH command output has its own opaque string `offset`.
- **Dispatch by id prefix:** `cmd_` -> `CommandManager`, `sub_` -> `SubAgentTree` (`subagents/tree-control.md`, `tools/subagent.md`), `res_` and `etr_` -> the groups permitted in this Run, whose owner checks the calling Session and the original Tool (`extensions/mcp.md`). A `term_` id fails `not_a_background_task` with the `terminal` call. A `ses_` id of one Sub-Agent below the caller is read as that Sub-Agent. Without the shell or `subagent` in the Run it shows and stops neither commands nor Sub-Agents.
- **Group callbacks:** Each gets a private request through `invoke_extension_handler` (`extensions/capabilities.md`). An exception, self-cancellation or invalid envelope is logged and skipped. The list reports missing groups and an unresolved id fails `task_unavailable`. Cancelling the caller drains the callback and ends dispatch. Group access and registration must still hold at invocation and publication. If access lapses after a group handled an id, the result is withheld and the call is never replayed.
- **Scope (D10):** commands of the caller's Session and its descendants, never a parent's or sibling's. The Tool rechecks cancellation and access after reading the tree, before acting on a command or Sub-Agent. A descendant's row carries `subagent`. An ancestor's stop uses reason `parent` and is delivered to the owning Session. Later texts name who stopped it from the reader's side. An id outside the tree fails `task_not_found` naming up to 5 running tasks.
- **`list`:** Sub-Agents breadth first (at most 1,000, all in `code_mode`), then background commands newest first, then active Tool calls of the caller's own Session. Command row: `id`, `type`, `command` (label), `subagent`, `status` (`running` | `exited` | `stopped` | `not_run`), `exit_code`, `exit_code_hex`, `still_running`, `runtime`, `log`, `log_incomplete`.
- **`status`:** running -> newest output and `next`; ended -> the ended shell result with its log file, acknowledged once persisted for the caller's own command. `not_run` carries `not_run_because`, because reading it withdraws the delivery that said why. From the third status of the same running command, `next` names the count (`_CHECKS_NAMED`).
- **`stop`:** the ended result, or success with a note when nothing or only leftovers ran. An unconfirmed kill fails `stop_failed` (retryable).
- It never waits and never sends input or messages; those requests are refused with the right call. Accepted dialects: `tools/shell/calls-and-results.md`.

## Server and WebUI

- App event `command_status_changed {command_id, session_id, status, still_running, processes, processes_observed_at}`, bridged in `server/_app_lifecycle.py`: once per change of a background command's status or remaining processes. `session_id` matters because a fork shares its source's History but not its commands. Shutdown stops reach clients through History after their reconnect (`server/events-and-reconnect.md`).
- `chat.history` and `chat.timeline` return `background_command_statuses`, `background_commands_still_running` and `background_command_processes`:
  - Sessions stores terminal outcomes from `background_command_statuses` when appending `bash` and `background_tasks` results and delivery Notes. History uses the latest visible outcome per command from the Session's fork point on (`sessions/history-api.md`). A stopped command keeps `stopped`. Otherwise exit 0 gives `completed`, another or unknown code and `not_run` give `failed`.
  - `CommandManager` supplies current status for every retained background command. A stored `running` result alone never establishes a live command.
  - An `after` read also carries every live command, so a caller learns that one it holds has ended. A `before` page omits these fields.
  - `subagent_background_commands` lists running commands of descendant Sessions under the direct child whose subtree runs them, regardless of reply target. History resolves only the Parent chains of `CommandManager.unfinished_background_owners()` (`subagents/tree-control.md`).
- `chat.stop_command {session_id, command_id}` -> `{stopped, status}` stops with reason `user`, or ends the processes a finished command left. `chat.command_output` -> `{status, still_running, processes, output}` with at most 200 clean lines. Both fail `command_not_found` for a forgotten id, another Session's command and one still inside its call.
- `chat.stop_all` stops background commands through `SubAgentCoordinator.stop_tree` without delivery; `chat.cancel_tool_call` stops a foreground command (reason `user`).
- WebUI (`webui/chat.md`): a `bash` row whose result has a `command_id` represents the background command, with a stop control, an output view (`CommandOutput.svelte`, polled every 2 s while anything runs) and a "Command ID" row. The Activity panel keeps it in running work; a Sub-Agent's row stays running while its subtree runs commands, and its stop uses `subagent.stop` with `scope: tree`. The Terminals panel never shows commands.

## PowerShell bootstrap

Every Windows command runs in a single-use `pwsh -NoProfile -NonInteractive` that reads one request from stdin, applies environment and workdir and executes the text unchanged in a fresh runspace.

- Without the shell's receipt for the request, the command did not run, whatever the exit code; with it, every exit code belongs to the command. A command that did not run fails `command_not_started` or shows `not_run`, never an exit code.
- PowerShell parses the original text; line numbers are the command's own. A syntax error, a write to a read-only variable (user decision 2026-10-29) and a read of a never-assigned one (2026-11-16) run nothing.
- The last executed statement decides the exit code, with the real code of a native program that determined it (user decision 2026-10-13). Where that cannot be attributed safely, plain pwsh's status applies.
- The compiled C# host is cached in the server user's home; an unusable cache only costs time.

### Guards

User decisions 2026-11-16 and 2026-12-20, also with full access: `Remove-Item` and `Move-Item` refuse a drive root, the user's profile and system folders, the data directory and every Project and Workspace root, whole or all contents at once; an empty path, a failed `Set-Location`/`Push-Location` and an unhandled write or copy error stop the script. Explicit error handling (`-ErrorAction`, `try/catch`, `&&`, `$?`) keeps its meaning, except that `-ErrorAction` cannot silence a protected folder. They prevent mistakes, not deliberate bypass, and do not cover `terminal` or POSIX bash.

Details of all of this: `tools/shell/powershell-bootstrap.md`.

## Failure hints

`shell_hints.annotate_failure` gives a result at most one `hint` with the next action; it never changes the command or its result. A false hint costs more than a missing one, so each hint ties the error to this command. `powershell_error: true` marks an error PowerShell emitted behind exit code 0. Order, conditions and exclusions: `tools/shell/failure-hints.md`.

## Environment layers

`shell_environment.py`, built fresh for every start, each layer over the previous:

1. Login base: the user's current environment (Windows registry, POSIX the server's), without vBot's own Python variables and venv.
2. Bundled ripgrep on `PATH`, the instance variables (`VBOT_DATA_DIR`, `VBOT_SERVER_PORT`, `VBOT_INSTALL_ROOT`) and, for a server run from a Git checkout, `<data-dir>/bin` with the launchers of that instance.
3. Output: `TERM=dumb` for commands, `TERM=xterm-256color` for Terminal Sessions.
4. Commands only: unattended defaults for Git editors and prompts, pagers, color and Python's encoding and buffering.
5. Commands only: `env` values, then granted credentials.
6. Agent processes: Scratch (`TEMP`, `TMP`, `TMPDIR`, `VBOT_SCRATCH_DIR`).
7. Commands only: Run identity (`VBOT_RUN_AGENT_ID`, `VBOT_RUN_SESSION_ID`, `VBOT_RUN_PROJECT_ID`) and `VBOT_UPDATE_HANDOFF`; an inherited token is always removed.

With Permission Rules the environment is confined: instance and Run identity variables and every credential vBot knows are withheld (user decision 2026-10-22), and only granted ones arrive. Credentials and the update token reach a Windows shell only through its stdin. Reasons, launchers, mailbox access and what is not withheld: `tools/shell/environment.md`.

## Constraints & Gotchas

- Trim stages (`| Select-Object -First/-Last N`): output reaches vBot only after the last stage. So the log holds the trimmed output, a `-Last` stage shows no progress and loses what it held on a stop, and `-First` ends the pipeline early (the program fails at its next write, `$LASTEXITCODE` stays empty). Keeping the rest would mean changing the command, which user requirement 1 of 2026-10-13 rules out; hints and texts explain it instead.
- The raw log is not the cleaned `output`: it can hold escape sequences, every state of a redrawn line and invalid UTF-8. `read` also ends a line at a lone `\r`, so its line numbers can differ from an output marker's count (`tools/read.md` -> Command logs). ANSI inference cannot tell an OEM or foreign code page, and characters PowerShell already replaced (native ANSI output through `Out-String`) are lost.
- Regional formats: numbers and dates follow the user's culture (user requirement 1 of 2026-10-13); only the UI culture is en-US. A German format prints `6,6` and parses `[double]::Parse('3.14')` as 314, which is why the description names the format.
- Console reads on Windows: a program that reads the console directly (`getpass`, `$Host.UI.RawUI.ReadKey()`, `CONIN$`) blocks until stopped, because `CREATE_NO_WINDOW` still gives the process a console nothing writes to. User decision 8 (2026-10-12) accepts this and adds a conditional hint for a silent, idle command. Reads from stdin and PowerShell prompts fail at once. On POSIX the shell has no controlling terminal, so opening `/dev/tty` fails at once.
- Process escape: children that break away from the Windows Job leave the tree, as the update handoff does. Linux guarded launches keep descendants under a child subreaper, including `setsid` and double-fork; other POSIX hosts track by session (`tools/os-processes.md`).
- Child exit codes come from Windows Job notifications, best effort: a missing `failed_programs` entry proves nothing, and POSIX reports none. Some non-zero child exits are normal answers, not failures (`tools/shell/calls-and-results.md` -> Ended results); the shell's own exit code always stays.
- A Python or Node child gets a safe selector captured at its start (module, script path, `-c`, npm command): at most 200 characters, never inline code, option values or trailing arguments.
- PowerShell job hosts (`&` at a pipeline's end, `Start-Job`) end with the command, with code 0xFFFFFFFF even after success. `process_tree` recognizes them by their command line at start and counts them in `jobs_ended`, not as failures. A bash `&` child stays and is reported as still running.
- Env grants are not a sandbox: a command can print or send an injected credential. The shell runs with the server user's full rights.
- POSIX commands get the server's environment, not a login shell's `PATH`.
- A warm shell starts before its call, so `env` values that configure pwsh itself (`DOTNET_*`) reach only the programs it starts (`tools/shell/environment.md` -> Base and changes).
- A Sub-Agent's background command delivers to the Sub-Agent's Session, also after its Run ended; what reaches the Parent is the Sub-Agent domain's concern (`subagents.md`).
- Old stored results with `process_id`, `delivery: "automatic"` or a `terminal_id` are plain rows; nothing folds them.

## Tests

These five guard the user requirement (Boundary); keep them when changing the shell, `background_tasks` or `terminal`:

- `test_command_manager_processes.py::test_a_command_gets_no_input_and_no_terminal`
- `test_shell_execution.py::test_powershell_prompts_fail_at_once`
- `test_shell_execution.py::test_a_command_that_asks_for_input_fails_with_the_non_interactive_hint`
- `test_background_tasks.py::test_background_tasks_sends_no_input_and_never_waits`
- `test_background_tasks.py::test_background_commands_are_never_terminals`

Suites, under `tests/core/tools/` unless noted:

- Shell Tool (shared `shell_test_support.py`): `test_shell.py` (preparation, authorization, launch errors), `test_shell_arguments.py`, `test_shell_permissions.py`, `test_shell_results.py`, `test_shell_background.py` (handoff, delivery, status fold), `test_shell_execution.py` (real host shells, SSH fallback).
- Hints: `test_shell_hints.py` (shared rules, long commands), `test_shell_hints_{powershell,processes,python}.py`.
- Windows bootstrap: `test_powershell.py` (real `pwsh`); protected roots from Runtime: `tests/core/runtime/test_runtime_shell_guards.py`.
- Environment: `test_shell_environment.py`; credential names: `tests/core/runtime/test_runtime_credentials.py`.
- `CommandManager`: `test_command_manager.py` (admission, stop, ownership, shutdown), `test_command_manager_{processes,output,delivery}.py`, `test_command_launch.py` (warm shells), `test_interpreter_host.py`, `test_process_tree.py`, `test_update_handoff.py`.
- `background_tasks`: `test_background_tasks.py`; tree control in `tests/core/subagents/test_subagents.py`.
- Server: `tests/server/rpc/test_chat_methods_runs.py`, `test_chat_methods_history.py`, `tests/server/test_app_events.py`.

Probe: `python -m scripts.tool_lab probe scripts/tool_lab/cases/shell.json` runs the call shapes of both Tools through production dispatch.

## Agent-facing text

Definitions, results, notes, hints, refusals and deliveries of `bash`/`powershell` and `background_tasks` are Agent-facing. Before you change, add or delete a sentence of them, read `tools/shell/agent-facing-text.md`; it records why each sentence exists. Update its row when you change a sentence, add one with a new sentence and delete it with the sentence.

## References

Read these only when your task matches - not by default.

- Accepted spellings, `env` rules, start failures, result fields, output shaping or `background_tasks` dialects -> `tools/shell/calls-and-results.md`
- Starting, tracking, cleaning, logging, stopping, delivering or recovering command processes; warm shells -> `tools/shell/command-manager.md`
- The Windows runner, its request, variable checks, guarded cmdlets, exit status or host cache -> `tools/shell/powershell-bootstrap.md`
- A failure hint's conditions, order or exclusions -> `tools/shell/failure-hints.md`
- The environment of commands, Terminals or watch checks, `vbot` launchers, mailbox access or withheld credentials -> `tools/shell/environment.md`
- Writing, changing, removing or reviewing any text an Agent sees from `bash`/`powershell` or `background_tasks` -> `tools/shell/agent-facing-text.md`
