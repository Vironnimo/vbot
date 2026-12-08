# Permission Rules: wiring

Where the rule library is wired in: which owner stores rule sets, resolves them, composes the Run's boundary, and checks which accesses. Read before changing a Boundary, ceiling or checker interface, or to find where a Tool or owner applies the rules.

## Users

- Stored rule sets: `agent.json` `permission_rules` (`agent/configuration.md`), `defaults.agent.permission_rules` (`settings.md`), the Project override `overrides.<agent>.permission_rules` (`projects/configuration.md`), `AgentProfile.permission_rules` of a repository profile (`projects/scanning.md` -> Permission Rules translation) and `TemporaryAgentConfig.permission_rules` / `.permission_ceiling` (`agent/temporary-agents.md`). Each owner normalizes on write; a stored set that does not normalize, an unknown part included, makes its document invalid and unwritable, never unrestricted.
- Resolution: `RuntimeAgent.permission_rules` (`None` or a set, which may restrict nothing) and `RuntimeAgent.permission_ceiling` (temporary Agents); provenance in `effective_config(...)["permission_rules"]` (`projects/resolution.md` -> Permission Rules).
- Run: `core/chat/_run_permissions.py::session_permissions` composes every Session boundary (Run, `permissions.session`, Cron watch checks), rebuilt before a Tool round once a rule source changed; Tools read `ToolContext.permissions`. `ToolContext.resolve_path(..., access=)` checks `read`, `write` and `start_dir` and raises `PermissionDenied` (`tools/file_state.md` -> Path resolution).
- Paths beyond the Tool target (listings, suggestions, search roots, instruction files, MCP roots, file references): `permissions/paths.md` -> Paths beyond the Tool target.
- Shell: `bash`/`powershell` check every call before launch and run it in a confined environment (`tools/shell.md` -> Permission Rules).
- Cron watch checks of a job with a ceiling: the command and URL at every check and when the `cron` Tool saves the watch (`automation/cron-watch.md`).
- Web Tools: `web_fetch` and `web_search` follow only Tool access, without rules or approvals (`permissions/approvals.md` -> User decisions); Shell and `analyze_image` keep the rules.
- Portal: `open` checks `http://localhost:<port>/` before any listener or probe (`tools/portal.md` -> Permission Rules).
- Terminal: `start` (program, folder), lines submitted at an integrated shell prompt, and `attach`/`status` only for terminals started under the same or narrower rules (`tools/terminal.md` -> Permission Rules).
- Restricted Session Recall reads stay in the caller's Agent and, with inherited ceilings, its tree (`tools/session_search.md`). `message_session` applies no permission boundary; the recipient acts with its own rights (`tools/message_session.md`).
- Ceilings: `AgentOverrides.permission_ceiling` of a Session, joined and never widened (`source` `parent` by delegation and `send`, `cron` for a fired Session), `CronJob.permission_ceiling` (`source` `cron`, `CronJob.ceiling()`), `TemporaryAgentConfig.permission_ceiling` (`source` `extension`).
- Editors and summaries: Agent and Session permission RPCs (`server/session-agent-rpcs.md` -> Permission Rules), CLI permission flags (`cli/agent-commands.md`), WebUI editors, Session badge and refused Tool rows (`webui/settings.md`, `webui/projects.md`, `webui/chat.md`). `permissions_block_text(boundary)` gives the text every Agent reads.
