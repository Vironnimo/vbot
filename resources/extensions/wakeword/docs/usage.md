# Wakeword routing

The local or remote Desktop must be connected to this server and share “Wakeword routing” under Settings > Share this computer. Your Session also needs that Computer in More Session settings > Computer. The user can add it there after the Run ends.

Use `vbot wakeword list` for Desktop ids, connection and access. With multiple eligible Desktops, add `--computer <id>` to `show` and `set` for the one the user means.

Use `vbot wakeword show` for the default and each wake phrase's model id, overrides and effective destination. To change one command phrase, add `--phrase <model-id>` to `set`. Without it, you change the default and keep overrides.

| User's goal | Command |
|---|---|
| Keep using this conversation, even after switching chats | `vbot wakeword set --session this` |
| Always send one phrase here | `vbot wakeword set --phrase <model-id> --session this` |
| Fix another Session from `vbot session list` and its owner | `vbot wakeword set --session <session-id>` |
| Follow an Identity Agent's current Session | `vbot wakeword set --agent <agent-id> --session active` |
| Start a new Session for each command | `vbot wakeword set --session new` |
| Return one phrase to the default Agent and Session | `vbot wakeword set --phrase <model-id> --reset` |
| Clear the default Agent and restore the active Session rule | `vbot wakeword set --reset` |

Use an Identity Agent id from `vbot agent list`. A fixed Session must be persistent and belong to that Agent. If it disappears, commands to it fail until the destination changes.

Read the saved destinations in the result. Mention any active command phrase that still goes elsewhere. The CLI leaves listening, detection settings and Live voice actions unchanged.
