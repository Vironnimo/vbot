# Shared CLI commands

## Parsing and dispatch

`cli/parser.py` uses `argparse` builders from `_parser_<area>.py`. Known areas load their builder, root help loads area summaries and an unknown area loads the full tree for suggestions. `build_parser()` exposes the full static tree. Agent and Project grammar lives in `_parser_agents.py`, Session and archive in `_parser_sessions.py`, chat and TUI in `_parser_chat.py`. Platform setup belongs with Channels in `_parser_channels.py`. Provider and Model grammar share `_parser_connections.py`. Keep shared arguments (including SSH location and Run wait), value readers, choices and help vocabulary in `_parser_common.py`.

- Normalize explicit area aliases before dispatch. Use `COMMAND_PATHS` for related actions in nested groups. Help teaches the readable path. Legacy spellings must reach the same leaf with the same arguments and dispatch id (`tests/cli/test_cli_consistency.py`).
- Parse errors say that nothing executed, suggest known commands, options or choice values and point to the selected command's help. With `--json` a bare group needs a subcommand. A usage error in this mode writes `invalid_arguments` on stdout as well as guidance on stderr and exits 2. Never echo unconsumed values for unknown options. They can be credentials. Reject conflicting setter and clear flags before calling a dispatcher.
- Descriptions should guide argument selection and show examples including the `vbot` executable. `tests/cli/test_cli_recovery.py` parses the published examples without dispatch and checks that recovery commands are usable.
- `_commands.py` loads the relevant `_dispatch_<area>.py`. Dispatchers call management operations directly when a caller did not inject an alternative. Keep operand boundaries intact, especially after a literal `--` and for Extension operation arguments. A payload option resembling `--json` or a target selector still belongs to the operation.

## Output and progress

The process entrypoint configures stdout and stderr as UTF-8 with `backslashreplace` for legacy Windows consoles. Keep machine-readable responses and content reads independent of layout. Central printers supply a fallback when a management result has no outcome text.

- `--output auto` formats records for terminal stdout, `human` forces readable records and `plain` preserves stable data without extra progress or completion notices. `formatting.record_fields` lays out the producer's fields without parsing or truncating values. JSON selects plain rendering. Lifecycle and Doctor retain their own reports.
- `_progress.py` shows elapsed time for long operations and meaningful phases announced by RPC or lifecycle owners. Calling a management operation outside CLI dispatch starts no progress thread. Finish progress before presenting results and clean it up even on interruption.
- Supported terminals get status symbols and color. Piped streams and dumb terminals get plain status labels without cursor movement. A nonempty `NO_COLOR` disables color. Help follows `color_enabled` too, even when Python's `FORCE_COLOR` is set (`tests/cli/test_cli_consistency.py`).

## Recovery

`_recovery.py` prints explanations and suggested inspection or help commands on stderr, including in plain mode. Configuration, value and OS errors produce normal failures. Use `_pagination.py` for catalogue paging with continuations on the same target.

- For bounded identifiers, derive candidates from the ids the command sent. Branch on `failure.code` for the failed resource, including when only one part of an `agent@project` address failed. For example, `project_not_found` leads to `project list` and `skill_not_found` to `skill inventory`.
- `agent_not_found` normally leads to `agent list`. That lists only Identity Agents, so the explanation also names `vbot project show <project>` for Team members without parsing the submitted address. A failure after saving a value must distinguish saved steps from remaining work and never suggest resending credentials (`tests/cli/test_cli_recovery.py`).
