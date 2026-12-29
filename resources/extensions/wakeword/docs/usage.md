# Wakeword routing

The Desktop must be connected to this server. Use `vbot wakeword list` for Desktop ids and connection status. If several Desktops support routing, including offline ones, add `--computer <id>` to `show` and `set` for the one the user means.

Use `vbot wakeword show` for the default and each wake phrase's model id, overrides and effective destination. For a named wake phrase, use `--phrase <model-id>` with `set`. Without it, you change the default for every phrase that inherits it and keep overrides. If the scope is unclear, ask before changing the default.

| User's goal | Command |
|---|---|
| Always send one phrase here | `vbot wakeword set --phrase <model-id> --session this` |
| Return one phrase to the default Agent and Session | `vbot wakeword set --phrase <model-id> --reset` |
| Make this conversation the default, even after switching chats | `vbot wakeword set --session this` |
| Set the default to another Session from `vbot session list` and its owner | `vbot wakeword set --session-id <session-id>` |
| Follow an Identity Agent's current Session by default | `vbot wakeword set --agent <agent-id> --session active` |
| By default, start a new Session for each command | `vbot wakeword set --session new` |
| Clear the default Agent and restore the active Session rule | `vbot wakeword set --reset` |

Use an Identity Agent id from `vbot agent list`. A fixed Session must be persistent and belong to that Agent. If it disappears, commands to it fail until the destination changes.

Read the saved destinations in the result. Mention any active command phrase that still goes elsewhere. The CLI leaves listening, detection settings and Live voice actions unchanged.
