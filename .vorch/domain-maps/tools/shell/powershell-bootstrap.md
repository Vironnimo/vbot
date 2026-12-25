# PowerShell bootstrap

Read when changing how a Windows shell starts a command: the runner, its request, the parser checks and guarded cmdlets, exit status, output route or the compiled host cache. Requirements and decisions: `tools/shell.md` -> Boundary.

`_powershell.py:powershell_bootstrap()` builds the `-Command` text of every single-use Windows shell, warm or cold. The shell loads the packaged `_powershell_runner.ps1` as a script block (SSH sends the same source on stdin), reads one request from stdin, applies environment and workdir, and executes the command text unchanged. The runner prints no diagnostics of its own.

## Request and receipt

- `powershell_request(command, workdir, changes, protected=())` returns ASCII `data`: a random nine-digit base code, then Base64 UTF-8 fields (workdir, command, newline-separated protected roots, environment changes). A bare name removes a variable; name, space and value set it. The launcher appends the name of a fresh Windows event; standalone input ends with `.`.
- The bootstrap reads `$input` to EOF, which avoids racing PowerShell's own stdin reader, so the command and its children get closed stdin and never the request.
- It signals the event once the request is applied and the guarded runspace is ready, before execution. Without this receipt the command did not start, even with exit code zero; after it, every exit code belongs to the command. The receipt adds no bytes to output or log.
- Refusal codes count only while the event is unsignalled: base = unreadable request, +1 = workdir not accessible, +2 = initial language mode cannot host the runner, +3 = failed guard import. An unreadable first field uses `REQUEST_UNREADABLE_EXIT_CODE`. Fixed codes are ruled out: a command that ran and exited with one was reported as not run and ran again.
- `_shell_results.not_run_problem` words the refusal for the foreground failure, the delivery and `background_tasks`. Only an unreadable request is retryable.
- The language-mode check runs before setup, `Add-Type` or cache access, without weakening the policy. A command that itself switches to `ConstrainedLanguage` still runs and is reported normally.

## Setup

- Allowed by user requirement 1 of 2026-10-13: UTF-8 console code pages, plain-text rendering, a host at least 200 columns wide, en-US UI messages. Number and date formats stay the user's. No shim, rewrite or `/dev/null` replacement.
- Environment removals use `[NullString]::Value`. PowerShell's location and the process directory both follow `workdir`. A warm shell undoes its waiting location first, including the drive's.
- The command runs globally (`AddScript(text, useLocalScope: false)`) in a fresh runspace: initial variables, `$PROFILE`, modules and preferences match a new no-profile shell, `$Error` is empty and `$LASTEXITCODE` unset. `VBotPowerShellHost` stays in the outer runspace and delegates to the original ConsoleHost, which avoids recursive delegation and keeps the runner usable when the command restricts its own language mode.

## Parsing

PowerShell's parser receives the original text, so `using`, `#requires`, `param` and named blocks keep their meaning, and errors carry the command's own positions. A syntax error runs nothing. Incomplete input, which bare `pwsh -Command` drops silently, gives a ParserError.

Two checks behave like syntax errors: they run nothing and use PowerShell's own message. A check that itself fails refuses nothing.

- Writes to a read-only or constant variable (`VBotUnwritableVariables`; user decision 2026-10-29): assignments in any scope form, `++`/`--`, `foreach` variables and parameter names, also in code that never runs, and literal targets of `Set-Variable` and `New-Variable` (`Set-Variable` wildcards expand against the runspace's names). A variable without AllScope (`$Error`, `$PSStyle`) counts only in the command's own scope or with `global:`/`script:`. `-Force` permits a read-only variable, not a constant. `-WhatIf`, computed names, `$env:HOME`, `$null`, `$input`, `$args`, `$PSItem`, member and index targets and `[ref]` arguments are left to PowerShell.
- Reads of a variable that is absent from the fresh runspace and never assigned (`VBotUnassignedVariables`; user decision 2026-11-16). It is no definite-assignment analysis: a write anywhere in the command, a parameter, a loop variable, `[ref]` or a literal `-...Variable` name counts. Automatic variables are exempt. Dynamic creation (dot sourcing, `using`, `Invoke-Expression`, `Import-Module`, `Set-Variable`, `New-Variable`, `Variable:`, `PSVariable`, `InvokeScript`) skips the check. A called script file or computed call target can assign globals, so reads after it in the same statement sequence are exempt; its argument reads and unrelated branches are still checked.

## Guards

User decisions 2026-11-16 and 2026-12-20. `_powershell_host.cs` subclasses PowerShell's own `Remove-Item`, `Move-Item`, `Set-Location`, `Push-Location`, `Get-ChildItem`, `Set-Content`, `Copy-Item` and `Out-File`, keeping parameters and aliases. Management and Utility load from `$PSHOME` before the guards, so later autoload cannot displace them. A failed import refuses the whole command (`guards_unavailable`, SSH refusal frame `3`).

Protected folders:

- Remove and Move refuse a drive root, a protected root, an ancestor containing one, and its complete direct contents (`folder/*`, also `*.*`, without `-Include`/`-Filter`). Named children and an enabled `-WhatIf` pass.
- The check covers the supplied path and the identity of the addressed directory, including short names, extended paths and intermediate junctions. A link outside the roots can itself be removed; a wildcard over its contents checks the target.
- Registered roots are compared lexically, so a local operation never opens other registered folders or their network shares. To protect a link by both names, the caller supplies path and target; Runtime does so for a linked data directory.
- Roots: the profile, Documents, Desktop, Downloads, both AppData folders, ProgramData, Program Files, Windows, and the request's roots: the data directory, local Project cwds and all Identity Agent Workspaces, which Runtime reads off the Event Loop for each local PowerShell Tool or Cron command. Readable neighbors of an invalid config stay protected.
- A refusal behaves like `throw`: `try/catch` can catch it, `-ErrorAction` cannot silence it.

Failed locations and writes:

- Explicit empty `-Path` values of the location and listing cmdlets, and an empty literal location, stop the command with PowerShell's binding message.
- An unhandled failed location change, `Set-Content`, `Out-File`, file redirection or `Copy-Item` stops the script. Implicit `Continue` becomes `Stop`; an explicit `-ErrorAction` or a non-default preference keeps its meaning, a typed `catch` gets the original exception, and a pipeline's own `&&`/`||` or a directly following test or save of `$?` stays in control. An outer check never covers earlier writes inside `(...)`, `$(...)` or `@(...)`; only PowerShell 7 passes the last pipeline's status through them.
- Direct write argument binding can fail before `BeginProcessing`. Only an `ErrorAction` PowerShell actually bound on this invocation counts then, never a previous visit to the same command or text the binder did not reach.
- A native exit code, native stderr or an upstream read error does not establish a failed write. With several file redirects on one expression, PowerShell 7 can mask an open error, which the host restores; Windows PowerShell 5.1 can crash there.
- No guard reverses a partial write or an earlier effect.

The guards prevent mistakes, not deliberate bypass: child-by-child pipelines (`Get-ChildItem folder | Remove-Item`), native programs, .NET calls and module-qualified cmdlets remain possible. `terminal` commands and POSIX bash have none.

## Exit status

User decision 2026-10-13: the last executed statement decides.

- Start with PowerShell's `$?` (0 or 1), then keep the real native or script code when runtime evidence shows that it determined that statement's status, also through a function, alias or script block. PowerShell's pipeline and control-flow semantics are not replaced with Bash's.
- Evidence comes from host notifications of native starts and ends plus a script lookup hook. A failed observer drops its evidence and never blocks the command. Assigning `$LASTEXITCODE`, or code that never ran, is no program exit.
- A failed native command left of `&&` supplies its code when it short-circuits directly. A `NativeCommandExitException` from `$PSNativeCommandUseErrorActionPreference` keeps the native code; a later unrelated error leaves the decision to PowerShell.
- `exit N` and `$Host.SetShouldExit(N)` keep their precedence, and a top-level `return` keeps the returned expression's status. The final reader captures `$?` before housekeeping and restores a false value, so a `clean` block sees the same status: `end { Write-Error 'bad' } clean { exit 7 }` stays failure 1.
- Where attribution is unsafe, plain pwsh's own status applies: `switch`, `ForEach-Object` script blocks, `Invoke-Expression`, and loops whose native call does not end every pass. A statement that does nothing can leave a stale `$?` (`cmd /c exit 5; if ($false) {}` gives 1). A pre-resolved `ExternalScriptInfo` (`& $commandInfo`) or a replaced lookup hook leaves script calls unobserved.

## Input and output

- With stdin closed, the `process` block of a command that reads the root `$input` must not run, as in plain pwsh; only then an empty upstream stage is added. `$env:input` or `$input` in an uncalled nested function does not count. The text is not rewritten.
- `$Host.EnterNestedPrompt()` evaluates the command's `prompt` once, writes it and returns, because delegating ConsoleHost's input loop would deadlock against the waiting outer runspace.
- The script feeds PowerShell's `Out-Default` with its error stream merged, as `pwsh -Command` does; native stdout and stderr pass as bytes without added buffering, also through aliases and functions. Rows the formatter still holds are dropped on an explicit exit, and so is output of `clean`, as in plain pwsh.
- Visible differences: call stacks show only the command's frames, `$MyInvocation.PipelineLength` counts the final reader, `$input.Reset()` succeeds on empty input, `Get-Runspace` shows the extra runspace, and the hook, host type and bootstrap command line can be inspected.

## Host assembly cache

- `_powershell_host.py` owns a disposable cache in the server user's `~/.cache/vbot-powershell-host/`, resolved before command environment changes. It avoids compiling the C# host in every shell (about 0.4 s of a cold start, and 37 MB of a waiting shell's memory). No provisioning or package build is needed.
- The key holds the source hash, the PowerShell version and home, and the MVIDs of the loaded PowerShell and core runtime modules. The server hashes the source once. A miss whose source changed meanwhile compiles in memory and publishes nothing.
- An entry is at most 1 MiB: a SHA-256 checksum and the assembly bytes. Only verified bytes are loaded, without a file lock. Checksums detect damage, not tampering: Permission Rules protect the cache from Tool writes in restricted Sessions (`permissions.md`), and the owning OS account is trusted.
- An exclusive file handle serializes builders, and an atomic rename publishes. An unusable cache, or a lock still held after 3 s, falls back to compiling in memory without changing the command's behavior.
- A waiting shell prepares host, parser, formatter and observer in a discarded warm-up runspace before it reads a request.
