# Failure hints

Read when adding or changing a failure hint, its conditions, order or exclusions. Wording and its reasons: `tools/shell/agent-facing-text.md`.

## Rules for every hint

- `shell_hints.annotate_failure(...)` returns at most one hint, first match wins. It never changes the command, its output or its exit code.
- It reads the first and last 4,000 output characters, since an error after long progress output ends it. Only a program's own `<program>: <path>: ... (os error N)` lines are collected from the whole output, because they stand between long results. The command is scanned whole, so every pattern over it must run in linear time.
- When the output holds a complete Python traceback, families that read error text start at the last traceback's exception line (`_Failure.error`): data the program printed before is not its failure.
- A false hint costs more than a missing one. Read the command outside strings, here-strings and comments, and tie an error to this command (cmdlet called, source line, path, failed program); an error text in a log that the command printed is no failure.
- A hint names a Tool only when `offers(name)` is true (`HINT_TOOL_NAMES`). Hints say "the files the output lists", never "above", because a delivery puts `Hint:` before the output.
- Hints that inspect or name paths check each exact path against `ToolContext.permissions` before a status or listing, and make no claim about a refused one.
- The Tool keeps no per-Session hint state, so a repeated failure gets the same text.
- Modules: `_shell_hint_guards.py`, `_programs`, `_syntax`, `_pipeline`, `_python`; shared facts in `_shell_hint_common.py`, PowerShell lexing in `_shell_hint_code.py`.

## Order

1. Whatever the exit code, Windows only, from the command and the errors it explains: a typographic quote that ended a string; a `\"` meant as an escape; a nested `pwsh -Command` whose variables the outer shell expanded; a function of the command hidden by a built-in alias of the same name.
2. Exit code 0, unless the host confirmed that PowerShell emitted no error: a prompt refusal, a command PowerShell did not recognize, or a `/dev/null` redirect, each with the sentence that the statement did not run. With failed programs also an unexpanded wildcard, only when the failed child's own `(os error N)` line names the same path.
3. Non-zero exit, the families: gh unknown JSON field; git conflict (names the operation's `--continue`/`--abort` or the stash); Python source as the command; PowerShell prompt refused; container TTY; end of input; unassigned variable; protected folder; failed location; POSIX command not found; PowerShell not recognized; Microsoft Store `python3`; Windows `find.exe`; PowerShell syntax; bash flags on aliases; `Select-String -Recurse`; `/dev/null`; unexpanded wildcard; script not found; module not found; already exists; port in use; permission denied; API rate limit. The input families precede the not-installed ones, so a prompt failure never reads as a missing program.
4. Still non-zero without a hint: fixed hints for exit code 124, only when the command calls `timeout` (vBot stops nothing by time), and for 126 and 137.
5. Late hints, whatever the exit code unless the condition says otherwise: output piped into `sc` (sc.exe failed); a part skipped after `&&`; a program that failed before `Select-Object -First`; an error PowerShell or Blender reported behind exit code 0; errors discarded by `2>$null`; Python source expanded by the outer quotes; a command that sleeps and reads a background log; `Select-String` matches printed as blank rows of an earlier table; separate listings combined under one header (exit code 0, no failed program).

Beside these: `rg_replace_hint` (top-level `rg -rn` at exit code 0 with a standalone `n` visible) joins any other hint. `ended_jobs_hint` follows any other hint when PowerShell ended job hosts and the command has a background `&`. The generic text for exit code 0 with `failed_programs` applies only without another hint, and not when the command reads `$LASTEXITCODE` or `$?` directly after every possible invocation of the failed program. A command that slept at least 20 seconds while the caller's own work runs gets the waiting hint when it has no other. A stopped command gets only the held-output hint.

## Errors behind exit code 0

- The host reports whether PowerShell emitted an error (`powershell_error`; stored in checkpoints). True without a better diagnosis gives the generic text and keeps separate advice about a failed child. False suppresses diagnoses derived from the output. When the formatter converted an error before the host saw it, or a script uses a captured formatter or its own SDK pipeline, the value is unknown.
- For unknown and older results the command must call the reported cmdlet, and the shown source line or missing literal path must belong to it. A compact error needs its own header and a matching operation in the command; a quoted diagnostic, text from a file reader or numbered `rg` matches establish nothing.
- Blender: a `--python`/`--python-expr` call with traceback and exception line, unless a non-zero `--python-exit-code` precedes the first script.

## Conditions that prevent false hints

- `\"`: the output must show an error it explains, such as a ScriptBlock argument error, a not-recognized term from after the quote, a refused extra argument, a rejected `Select-String` regex, a `SyntaxError` with a failure, or a failed program naming a piece of the split argument. A `\"` at a statement start gets its own hint. An early `\"` that exposed a `<` gets the quote hint, a real `<` redirection the redirection hint.
- Nested `-Command`: only variables the inner code assigns, or `$_`/`$PSItem` in its blocks; others may be the outer shell's on purpose. Escaped `$`, single quotes and subexpressions are left out.
- Not recognized (English and German): bash commands get their PowerShell form (`head`, `tail`, `wc`, `test`, `env`, `chmod`), bash keywords the syntax hint, a term with whitespace, `$(` or a leading backslash none, a path the missing-file hint. One unique same-verb command a single edit away in the script gives a spelling suggestion. A later pipeline stage adds that the pipeline did not run, since PowerShell resolves every command of a pipeline before it starts one.
- Description sent as the command, checked first in both not-found families: one line of at least three plain words, the first capitalized and missing, without a flag, cmdlet hyphen or file dot. It is not compared with the call's `description`, which Models also fill with a copy of the command.
- `/dev/null`: the output must report the path as a failure. A diff header naming it does not count.
- Unexpanded wildcard: a word with `*` and a path mark that the program reported as written, or any word with `*` that the program's own `(os error N)` line names. The `-g` example needs a dot in the file pattern, since `test*` can mean folders. git's `did not match any file` and a ParserError are excluded, and so are cmdlets, which expand wildcards themselves.
- Brace expansion (`src/{a,b}.py`): only with PowerShell's "Missing argument in parameter list" (English or German) and a path character directly before the brace, so script blocks do not count.
- Function behind an alias: defined in the command and called after its body, which can use the alias itself; not when the command removes an alias.
- Blank matches: a top-level statement ends in a `Select-Object` with properties (no `-ExpandProperty`, no `Out-String` after it), a later one in `Select-String`, and at least two blank rows follow a table rule in the output.
- After `&&`: Windows, the last top-level statement, a chain without `||`, and a first program whose only failed run has the command's exit code. A `Select-Object -First` stage without `-Wait` lets its pipeline succeed, so it is skipped.
- `Select-Object -First N` (without `-Wait`): the stage closes the output after N lines and PowerShell moves on; a program that writes again fails at that write, one that does not finishes its work. The hint needs the stage directly after a failed program that does work (never a query such as `git log` or `rg`), as the first stage of a top-level statement without `&&` or `||`. A stop is claimed only with the closed output's own error, the program run once, and N lines reached. Otherwise the stage must be the last, the errors must go into it (`2>&1`), and the statement's own lines must provably reach N (`_own_lines`: every other statement prints nothing or one literal string). A visible reason (`_ERROR_LINE`, several languages and marks) drops the rerun advice.
- Discarded errors: Windows, a failed program behind `2>$null` or `*>$null`, no visible error line.
- Python interpolation: a direct Python `-c` call at exit code 0 whose double-quoted source holds unescaped, unscoped variables. Variables assigned before at top level, scoped ones, whole-variable arguments, literal and here-strings, subexpressions and uncertain boundaries are excluded. At most three names of 40 characters.
- Module not found reads `workdir`: script run by path (same call with `-m`, or with `PYTHONPATH` when its directory is no module name), missing submodule, module only in direct subdirectories, unknown package. A process that ran elsewhere (`-m`, `<string>`, `<stdin>`) had the start directory on its path. Suggested calls keep the interpreter, its options and the arguments up to 400 characters. No text asks to create the module.
- Permission denied never suggests elevation on Windows, since reading a directory as a file causes it too.
- Exits that are normal answers (`counted_failures`; `tools/shell/calls-and-results.md` -> Ended results) get no hint.
