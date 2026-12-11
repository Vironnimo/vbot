# vbot Tool

Only the hidden built-in App Agent receives the private `vbot` Tool. Its trusted profile supplies the Session Grant. Dispatch checks the current Agent's profile and Tool access, also when resuming an approved command. Chat omits the Tool from both the Provider request and dispatch when an existing prompt epoch pinned it without the current grant. An ordinary Agent with the bundled `vbot-docs` Skill uses its shell (`shell.md` -> Permission Rules).

`core/tools/vbot.py` accepts argument strings and optional text for standard input. A leading `vbot` is optional. The runner (`vbot_cli_runner.py`) invokes the application's CLI directly, so each value stays one argument, including quotes, spaces and shell punctuation. The Runtime supplies the data directory and active listen address. The CLI owns syntax, credentials, operations and their normal validation. A terminating command returns its exit code and captured output. Nonzero exits report the CLI diagnostic as a Tool failure. A silent nonzero exit asks the Agent to inspect the state before repeating a change. Truncation flags appear only for streams that omitted bytes. The normal Run identity and the update handoff identify the Agent and its Session for commands that use them.

When the App Agent's Run is restricted, the bound CLI parses the command before execution. Changes to any Agent's Permission Rules, Tool or Skill access, delegation or working scope, including Project overrides and shared permission defaults, request one-time user approval. This also covers saving or deleting a shared Permission Profile and assigning or clearing one on an Agent. A restricted Run supplies profile rules through stdin. The approval binds the original arguments and stdin and displays the concrete profile rules reviewed for this change. Dispatch rechecks the Agent's authority and sends the reviewed snapshot to the CLI with the original input. A profile change that no longer matches the review requires a fresh call. Loading, disabling or configuring Extensions, invoking Extension management operations, and redirecting Skill directories or the Claude Agent executable also require approval. Changing Channel member Tool access, a group admin or the Channel account identity also uses the access-change review. Reading Channel access, Extension schemas or settings runs directly. Host files used as command inputs are subject to the Run's path permissions. For Extension operations, the parsed live schema identifies every document supplied as a file. The CLI opens the reviewed targets only after the whole set passes the Run's path checks. Documents supplied through stdin are content. A full-access Run needs no access-change approval.

The command contract and the reference files that teach it belong to `../cli.md`. `tests/core/tools/test_vbot.py` and `tests/cli/test_app_agent.py` cover dispatch, review, argument classification, output and the update handoff.

Setting or clearing a Channel's full mailbox grant, enabling a Channel with a mailbox or Telegram chat grant, and restoring Channel configuration documents use the same access-change review. When the preflight finds no grant, activation requires that the saved result still has no grant (`channels/config-lifecycle.md`). A file approval alone retains this precondition when the CLI is resumed. Reviewed Channel updates and activations carry the `access_review_basis` across both CLI invocations (see `channels/config-lifecycle.md`).

The review covers creating a Telegram Channel, switching to Telegram, or changing a Telegram Channel's main Agent or credential reference. Preflight status and the same request-only precondition protect main-Agent and credential changes if the platform changes before the write.

## Agent-facing text

| Wording | Reason |
|---|---|
| `Run a vBot CLI command on this instance. Use the vbot-docs Skill or pass --help for command syntax.` | Tells the Agent where its command acts and how to discover syntax (F1). |
| `Arguments after vbot, one string per argument, such as ["config", "get", "server.timezone"].` | Shows how a familiar CLI command maps to the Tool's input (F2). |
| `Text for commands that read standard input.` | Supports commands whose input is a document or a multiline value (F2). |
| `The vbot Tool is available only to the App Agent.` / `The vbot Tool is unavailable to this Agent.` | Identifies a non-owner or a Tool policy that refuses the call, also after waiting for approval (F5). |
| `This command changes Agent access.` / `The access change was not approved.` | Identifies the user's decision and the outcome of a refusal (F4). |
| `Channel access changed. Run the command again to request approval.` | The approved account or chat grants no longer match the Channel and need a new decision (F4). |
| `The Channel now has a mailbox access grant. Run the command again to request approval.` | Explains an activation blocked by a grant saved after the CLI preflight and guides a fresh review (F4). |
| `The Channel now has Telegram chat grants. Run the command again to request approval.` | Explains why a parallel edit blocked Channel activation and gives the recovery step (F4). |
| `This change now affects Telegram access. Run the command again to request approval.` | A concurrent platform edit turned a binding change into Telegram access, so the CLI needs a fresh review (F4). |
| `No documents were read. The reviewed file paths could not be confirmed. Submit the command again.` | The live schema or resolved paths changed before the files could be opened, so the Agent needs a fresh review (F4). |
| `No command ran. Try again once the local vBot server is listening.` | Names the unavailable runtime dependency before a command can start (F5). |
| `vbot exited with code …` followed by CLI output | Preserves the command owner's diagnosis. With no diagnostic, `Check the current state before retrying.` avoids replaying an uncertain change (F4). |
