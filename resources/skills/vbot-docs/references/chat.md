# Chat from the shell

For a human-operated terminal conversation, use `vbot tui`. It requires interactive stdin and stdout; do not launch it from an automated shell Tool. `vbot chat` without a message in an interactive terminal opens it too. Use `vbot chat` below to send a message and read its answer from a script or Agent.

`vbot chat` sends one message to an Agent Session, waits for the Run it starts (up to `--wait SECONDS` when supplied), and prints the answer.

```bash
vbot chat [--command] [<prompt> | --file <path>] [--wait SECONDS] [--agent <agent>] [-c | --session <session-id> | --project <project-id> | --workspace | --ssh <host> <absolute-path>] [--ephemeral] [--attach <path>]... [--model <provider/model-id>] [--thinking-effort <effort>] [--temperature <0.0-2.0>] [--top-p <0.0-1.0>] [--json]
```

- The operator can start a Session on an SSH host with `vbot chat --ssh <host> <absolute-path> <prompt>` or `vbot tui --ssh <host> <absolute-path>`. The Session keeps that working directory. Starting a Run there requires the operator to select Full Access explicitly for the Agent or Session. A restrictive inherited permission ceiling blocks the Run.
- `<prompt>` is the message. For long or multiline text in a local file, use `vbot chat --agent reviewer --file notes.md`; `--file` cannot be combined with a positional message or `-`. With `-`, or without `<prompt>` and `--file`, the message is read from piped stdin; without a message source the command fails with a usage error and sends nothing.
- `--attach <path>` sends a local file with the message, such as an image, a PDF or a text file; repeat it for several files. With attachments the message text can be omitted. A file that cannot be read or uploaded sends nothing.
- `--agent` takes an Identity Agent id or `agent@project`; the default is `main`.
- Session choice:
  - Neither `-c` nor `--session`: every call creates a fresh Session.
  - `-c` (`--continue`): continues the Agent's most recently active conversation Session. Sub-Agent, reflection, Cron and Channel Sessions are never selected. Without a conversation Session it starts a fresh one.
  - `--session <session-id>`: continues that Session of the Agent. `vbot session list --agent <agent>` lists its Session ids.
  - A new Session works in one place for its whole life: by default the Agent's default Project (`vbot agent show` prints it as `default_project`), or its Workspace when it has none. `--project <project-id>` starts it in that registered Project instead, and `--workspace` in the Agent's Workspace. A continued Session keeps working where it started. An `agent@project` address always works in that Project and refuses `--project`, `--workspace` and `--ssh`.
  - Choose at most one of `-c`, `--session`, `--project`, `--workspace` and `--ssh`.
  - `--ephemeral` makes the new Session a throwaway one, for a one-off question or a test: it never becomes the Agent's current Session, is not listed, searched or reviewed for learning, and is deleted permanently 24 hours after its last message. Continue it until then with `--session <session-id>`; `-c` never selects it and cannot be combined with `--ephemeral`.
- `--model`, `--thinking-effort` (`none|minimal|low|medium|high|xhigh|max`), `--temperature` and `--top-p` are saved on the Session and apply to every later Run in that Session, whichever client sends the message. Omitting them keeps the Session's saved values. They never change the Agent's configuration; `vbot agent update` does that.
- In an Agent Run, slash-prefixed input such as `/new` is sent as message text. To execute a vBot Slash Command, use `--command`, for example `vbot chat --command /status`. An unknown command is refused. A Slash Command cannot start an Ephemeral Session.

```bash
vbot chat "Summarize today's calendar"
vbot chat --agent coder@vbot -c "Continue with the next step"
git diff | vbot chat --agent reviewer --model openrouter/anthropic/claude-sonnet-4
vbot chat --agent researcher --session <session-id> --json "List the sources you used"
vbot chat --agent coder --project my-repo "Run the tests and fix failures"
vbot chat --ephemeral "Translate 'Feierabend' into English"
vbot chat --agent reviewer --attach screenshot.png --attach report.pdf "Does the report match the screenshot?"
```

## Output and exit codes

- To bound the wait after the server accepts a Run, add `--wait SECONDS`. Use `0` to return immediately after acceptance. If the result is pending, run the printed `Next:` command to read that exact Run. It is safe to repeat and keeps the original server target. A retained Run returns its available events and answer. `events_truncated: true` means earlier Tool details may be missing. A saved result from Session history has `source: history`. It contains the final status and answer excerpt. When truncated, its next command opens the exact Run transcript. Tool calls and Usage are unavailable in this result.
- With saved ids, resume on the original server using `vbot session wait <session-id> --agent <agent> --run <run-id> --json`. Add `--wait SECONDS` to bound this read too.
- stdout holds only the answer on completion: the text of the Run's final Model step. In a terminal, the text of every Model step streams as it arrives.
- stderr holds progress lines for Tool calls, Tool errors and Provider retries when stderr is a terminal or with `--output human`, then a completion line identifying the outcome. A completed Run includes a `Continue:` command for its Session. After `/new`, the continuation starts a fresh Session. `--output plain` omits the completion line. Failures print an `[ERROR]` line with the reason and `Next:` inspection commands on stderr in every output mode.
- `--json` prints one JSON object on stdout instead of the answer text: `agent_id`, `session_id`, `ephemeral` (whether the Session is an Ephemeral Session; `null` for a queued message or a Built-in Command), `attachments` (the uploaded files with `attachment_id`, `filename`, `media_type`, `size_bytes`), `run_id`, `status`, `model`, `message`, `tool_calls` (each with `id`, `name`, `arguments`, `is_error`, `error`, `result_preview`), `usage` (token counts summed over the Run), `duration_ms`, `error`, `agent_overrides` (the Session's saved overrides when this call set any, else `null`), `queue_item`, `command`. `status` is one of `completed`, `pending` (with a read-only `next_command`), `failed`, `cancelled`, `interrupted`, `queued`, `command`, `unknown`, `accepted`.
- Exit codes: `0` completed Run, pending Run after the requested wait, handled Built-in Command, or recovered input acceptance with successful inspection; `1` failed, cancelled or interrupted Run, queued message, lost connection to the Run, or failed request; `2` usage error; `130` Ctrl-C. Interrupting `vbot chat` requests cancellation. Interrupting `vbot session wait` only ends that local wait.

## Busy Sessions and lost connections

One Session runs one Run at a time. When the chosen Session is busy, the message enters that Session's Queue: the command exits `1`, names the queue item, and does not wait for an answer. The queued message still runs after the current Run ends; sending it again queues a second copy.

To edit or remove a queued message, or steer the current Run with it, the user opens that Session in `vbot tui` and presses F6.

For the Agent that runs this shell command, `-c` selects the Session of the current Run whenever that Session is its most recently active conversation, so the message waits in the Queue behind the current Run. Use `--session` with another Session id, or omit `-c` for a fresh Session.

If sending an ordinary message loses its reply, the CLI retries that same submission once without creating another message. A recovered acceptance reports `status: accepted`, `input_id` and `input_state` when its live Run response is gone; this confirms acceptance, not Run completion. The CLI reads the Session and Queue and recovers the exact Run's answer excerpt when available, disclosing any truncation. Commands beginning with `/` are not retried. A separate CLI invocation sends a new message. If acceptance remains uncertain, `--json` reports `status: unknown` with its `input_id`; a known failure while preparing or sending the message reports `status: failed` and an error. Session overrides saved before a send failure still apply.

A recovered acceptance with `session_available: false` belongs to an archived or deleted Session; the CLI confirms the earlier admission without recreating it.

When the connection to the Run is lost, the command exits `1`. Follow `Next:` to read the result of the same Run.
