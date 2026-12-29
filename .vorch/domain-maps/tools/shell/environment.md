# Shell environment details

Read when changing which environment a command, Terminal or watch check starts with, the `vbot` launchers on `PATH`, mailbox access from the shell, or what a restricted Session withholds. The layers and their order are in `tools/shell.md` -> Environment layers.

## Login base

Windows reads a fresh user environment block through native calls (registry `PATH` included, so newly installed programs are found), walked by UTF-16 units so that non-BMP characters keep the following variables intact. POSIX uses the server's environment. vBot's own `PYTHONHOME`, `PYTHONPATH`, `VIRTUAL_ENV`, `__PYVENV_LAUNCHER__` and the venv on `PATH` are removed.

## Launchers and instance variables

- The packaged ripgrep leads `PATH` when its digest check passes, also in a restricted Session; the command checks apply to `rg` as to any program. A missing or damaged binary leaves the shell usable.
- `VBOT_DATA_DIR`, `VBOT_SERVER_PORT` and `VBOT_INSTALL_ROOT` are set exactly when the server has them.
- A server running from a Git checkout without `VBOT_INSTALL_ROOT` also leads `PATH` with `<data-dir>/bin`, where `provide_instance_command` writes missing or changed launchers (`vbot.ps1`, `vbot.cmd`, `vbot.exe`, sh `vbot`) that run the checkout's CLI with the server's interpreter, data directory and port. `vbot.exe` serves programs that start `vbot` without a shell. Without them `vbot` reaches the installed instance: a dev-server eval once changed the user's live data that way. Installed servers keep the installation's `vbot`.
- Each Runtime gets its own immutable `CliLaunchers`. Local commands, Terminals and watch checks build their `PATH` from it. Only the installed branch sets `uses_public_cli`, so a missing checkout launcher cannot make a CLI suggestion target the installed server.

## Unattended defaults

- `GIT_EDITOR` accepts a message git prepared (`--continue`, `git revert`, `commit --amend`) and fails with the `-m` fix when the message is comments only (lines below the `commit -v` scissors line are no message). `GIT_SEQUENCE_EDITOR` fails with its fix, so `rebase -i` never reports a rebase that changed nothing. Git runs both through `sh -c '<editor> "$@"'`, so each value is sh builtins ending in a function that takes the file name; `GIT_EDITOR` overrides `core.editor`.
- `GIT_MERGE_AUTOEDIT=no`, `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`, `GIT_PAGER`/`GH_PAGER`/`PAGER=cat`, `NO_COLOR=1`.
- `PYTHONIOENCODING=utf-8`, because vBot decodes UTF-8; `PYTHONUNBUFFERED=1`, because Python otherwise holds piped output and the live log shows nothing; `PYTHONUTF8=1` unless the login base sets it, because `open()` otherwise reads UTF-8 files in the Windows code page and garbles them silently. The Agent's `env` overrides all of them.

## Credentials and Scratch

- The launch worker resolves credentials from one snapshot and registers their values for output masking before it builds the environment.
- `TEMP`, `TMP` and `TMPDIR` point at the Scratch folder's `tmp/` child, `VBOT_SCRATCH_DIR` at the folder; missing directories are recreated at every launch (`tools/scratch.md`). The result names an explicit variable this layer overrides. A credential or Agent Secret for a Scratch variable is refused before it is resolved.
- Scratch is optional: on `ScratchUnavailableError` the command runs with the normal temporary directories, without a failure or a new Agent-facing text.
- `CommandManager.busy_addresses()` names Sessions with pending launches or unfinished commands, so Scratch retention keeps their folders.

## Mailbox access

The bundled `himalaya` Skill grants the virtual `env_keys` name `VBOT_HIMALAYA_CONFIG`. Only an explicit local request puts the verified CLI on `PATH`, visible to the command checker. The live Email Channel grant is checked independently of Skill and environment grants, and again before launch. The temporary accounts file lives as long as the command, background execution included; the Tool pool creates and removes it, also after a failed launch, and CLI grants are released first. Command-local passwords are masked. Scope and revocation: `channels/email.md` -> Full mailbox access.

## Confined environment

For Sessions and Cron jobs with Permission Rules (`confined=True`):

- The instance and Run identity variables are removed, and the ordinary `<data-dir>/bin` leaves `PATH`; the scoped CLI entry point replaces it (`tools/shell.md` -> Permission Rules). Scratch variables stay.
- The login base loses every credential vBot knows (user decision 2026-10-22), before granted ones are applied, so a granted credential arrives and nothing else does. A Provider key the server got through its environment otherwise reached every restricted command.
- The names come from `Runtime.environment_credential_names()`, read at each start: Provider Connection keys with Account variants, Channel tokens, loaded Extensions' secret `env_key`s, web search and fetch keys, the data-directory credentials, and every name resolved through `resolve_environment_credential` in this process. Windows compares case-insensitively. Each owner keeps its own names; the Runtime only joins them.
- Not known, so still inherited: a disabled Extension's secret field, and a name only an MCP server or another Agent's grant uses until it is first resolved after a start.
- The shell Tool, the terminal Tool and Cron watch checks pass the names. Removals travel in `changes`, so the warm shell's `base` still matches.

## Base and changes

`command_environment` returns `base` (layers 1-4 without Run identity, the same for every call; what a Windows shell starts with and a warm shell's claim compares) and `changes` (layers 5-7: set or remove). `complete()` is the whole environment, which POSIX shells start with. On Windows the changes travel in the request: credentials and the update token go only over the shell's own stdin, never into a log or command line, and no Session's paths reach another command's shell.

- A call that sets an empty value starts its own shell with `complete()` and `warm=False`, because `SetEnvironmentVariable(name, '')` removes the variable on .NET 8 (pwsh 7.4).
- pwsh itself starts with `base` only: `DOTNET_*` settings or `POWERSHELL_TELEMETRY_OPTOUT` from `env` reach the programs it starts, not pwsh. `PSModulePath` from `env` replaces the value pwsh extended with its own module folders.
- `unattended_command_environment()` is `base` for commands outside a Run (Cron watch checks). `terminal_environment()` has layers 1-3; Agent launches add layer 6 (`tools/terminal.md`). Operator Terminals and vBot's own temporary files keep their own.
