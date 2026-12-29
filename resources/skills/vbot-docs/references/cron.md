# Automations

Schedule an Agent Run at a time, repeatedly, at every occurrence of a calendar event, whenever a request reaches the job's webhook URL, or when an email Channel of the Agent receives a mail, on a program request, or on server startup. A bare Agent id targets an Identity Agent; `agent@project` targets that Project Agent.

```bash
vbot automation list
vbot automation events <from> <to>
vbot automation runs [<job-id>] [--limit <count>] [--before <run-key> | --all]
vbot automation runs --failed
vbot automation activity
vbot automation overview
vbot automation mark-read <job-id> [--through <run-key>] [--alert-at <timestamp>]
vbot automation convert-to-reminder <job-id>
vbot automation show <job-id>
vbot automation create <agent> [--prompt <text> | --file <path>] [--name <name>] (--cron "<five fields>" | --every <minutes> | --at <iso-datetime> | --event <event-id> [--event-time "<event time>"] | --webhook | --task | --on-startup once|always | --email <channel-id> [--email-from <address-or-@domain>]... [--email-subject <text>]) [--repeat <count>] [--same-session | --session <session-id>] [--working-project <project-id> | --no-project] [--model <provider/model>] [--thinking-effort <level>] [--notification-policy all|errors|muted] [--deliver app|chat|none [--channel <channel-id> --chat <chat-id> [--thread <thread-id>]]] [--watch <command-or-url> [--watch-runs on_change|always]]
vbot automation update <job-id> [--agent <agent>] [--name <name>] [--prompt <text> | --file <path>] [--cron "<five fields>" | --every <minutes> | --at <iso-datetime> | --event <event-id> | --webhook | --task | --on-startup once|always | --email <channel-id>] [--email-from <address-or-@domain>... | --clear-email-from] [--email-subject <text> | --clear-email-subject] [--event-time "<event time>"] [--repeat <count> | --clear-repeat] [--same-session | --session <session-id> | --clear-session] [--status active|paused] [--working-project <project-id> | --no-project] [--model <provider/model> | --clear-model] [--thinking-effort <level> | --clear-thinking-effort] [--notification-policy all|errors|muted] [--deliver app|chat|none [--channel <channel-id> --chat <chat-id> [--thread <thread-id>]]] [--watch <command-or-url> | --clear-watch] [--watch-runs on_change|always]
vbot automation enable <job-id>
vbot automation disable <job-id>
vbot automation delete <job-id>
vbot automation secret <job-id> [--rotate]
vbot automation retry-delivery <job-id> [--channel <channel-id> --chat <chat-id> [--thread <thread-id>]] [--json]
```

To find a Calendar event id for `--event`, pass an ISO date range to `vbot automation events <from> <to>`. Both dates are included. To create, edit or delete the appointment or personal reminder itself, use the `calendar` Tool or Calendar in the WebUI.

`runs` lists finished Runs across jobs. Pass a job id for that job's Runs, including active ones. Use `--failed` across jobs to find failures. To process every matching Run in a script, use `vbot automation runs --all --json`. To mark results read, take the Run key from `runs` for `--through` or the unread alert timestamp from `show` for `--alert-at`. For a job whose `show` result allows conversion, `convert-to-reminder` creates a calendar event and keeps the job.

Use `activity` for pending notifications and `overview` for Run totals over the last 24 hours and the last 7 days, plus upcoming jobs. In `events`, `activity` and `overview`, follow `Next:` for another text page or use `--all` to show every row. `--json` gives the server's whole report. For a script that requires a complete projection, add `--all` so it receives an error when the server reports an incomplete result.

Create requires exactly one schedule: `--cron` is minute/hour/day/month/weekday, `--every` is a positive whole-minute interval, `--at` is a one-time ISO timestamp, and `--event` is a calendar event id. Cron and offset-free timestamps use `vbot config get server.timezone`. Choose a future date for one-time jobs.

An `--event` job runs once at every occurrence of the event. `--event-time` says when: `start` or `end`, optionally `+` or `-` a duration in minutes, hours or days of at most 31 days, such as `"start - 30m"` or `"end + 1h"`; the default is `start`. The job follows moved occurrences, skips removed ones and is deleted together with its event. The Run receives the prompt together with the event's title, time, location and description. `--repeat` is not available for it. On update, `--event-time` alone changes the time of a job that already has an event.

A person configuring an Automation can choose `--task --name <name>` to let a program send its own prompt. Each accepted request has a receipt and result. Submit JSON with `prompt` and an optional `session_id` to its URL using Bearer authentication. Reuse an Idempotency-Key when retrying the same task and GET the returned `status_url` with the same secret. A Session id must belong to this Automation. The program always receives the result, including when the Automation also delivers a copy to vBot or a Channel.

A person can choose `--on-startup once|always` with a prompt for the next eligible server start or every start. Changes arm the job for a future startup. The update command arranges its own continuation in its Session. Agents can inspect program and startup Automations and cannot configure them.

A `--webhook` job runs whenever a POST request reaches its URL, `/api/hooks/<job-id>` on vBot's server address, and proves the job's secret: with the header `Authorization: Bearer <secret>`, or as a GitHub webhook whose secret is the job's secret (`X-Hub-Signature-256`). vBot makes the secret; create prints the URL, who can reach it and the secret, `vbot automation secret <job-id>` shows them again, and `--rotate` replaces the secret, after which requests with the old one are refused. Services on the internet, such as GitHub, reach the URL only while vBot is open to the internet with a public URL (`vbot application access show`). The Run receives each request's arrival time, selected headers (such as `X-GitHub-Event`) and body, at most 16,000 characters of it, as data; a body over 256 KB is refused. GitHub's setup ping starts no Run. vBot acknowledges repeated signed bodies without another Run for the life of the secret, including after a restart. Requests that arrive while a Run is busy wait and reach the next Run together, at most 10 requests and 16,000 characters; the oldest are dropped first and the Run is told. `--repeat` counts Runs. Paused, deleted and non-webhook jobs answer like unknown URLs.

Send webhook bodies as UTF-8. Plain text can also declare a supported charset in `Content-Type`, for example `text/plain; charset=windows-1252`. On `400 invalid_encoding`, resend as UTF-8 with a matching `Content-Type`.

An `--email <channel-id>` job runs on matching mail that no Channel conversation takes. `vbot channel list` shows the Channels, and a Project Agent's job cannot use one. `--email-from <address-or-@domain>` matches a From header address or domain such as `@example.com`. Repeat the flag for several. A Channel with trusted authentication servers also requires them to verify the From domain for this filter. Without them the From header alone is used and can be forged. The individual mailbox remains unverified. `--email-subject <text>` matches part of the subject, ignoring case. Omit both filters for every mail handed over. On update, omitted filters stay, a new `--email-from` replaces the senders, and `--clear-email-from` and `--clear-email-subject` remove a filter. The Run receives metadata, text (at most 16,000 characters), From-domain verification and attachment names as mail data. When the Run includes `mailbox_reference`, use the `himalaya` Skill to locate that mail or download attachments if the task needs them. Mails that arrive while a Run is busy wait and reach the next Run together, at most 10. The oldest are dropped first and the Run is told. `--repeat` counts Runs.

Names need not be unique and default from the prompt when omitted. `list` returns exact ids, schedule, remaining fires, next fire, Session target, delivery, watch, last outcome/error and a shortened prompt. Use `show` for the complete prompt and saved record before editing. Create/update/enable/disable report the saved state; that does not prove the scheduled Run has executed.

Recurring schedules are unlimited unless `--repeat` sets a finite number of future fires. On update, `--repeat` replaces the remaining count and `--clear-repeat` removes the limit. A recurring job waits for its Run to finish before scheduling its next occurrence; repeated failures eventually stop it. Inspect `last_outcome` and `last_error` when troubleshooting.

A fire missed while vBot was not running, for example while the server was off or the computer was asleep, starts once when vBot runs again, for the most recent missed time. Earlier missed times do not run separately. An `--event` job instead starts late for each missed occurrence while that occurrence is still relevant: until the event starts when the job was due before it, until the event ends when due during it, and otherwise until the next occurrence starts. That Run receives a System Reminder with the due time, the actual start time and the earlier missed times. To have a late Run skip the work, say so in the prompt, for example "Skip this if it starts more than 30 minutes late."

By default each Run starts a fresh Session. With `--same-session`, the first Run starts a conversation and later Runs continue it. Archiving that Session starts a new conversation at the next Run. On update, omission preserves the current target; `--clear-session` restores fresh Sessions. A pinned Session must belong to the chosen Agent. Other omitted update fields stay unchanged.

For new Sessions of an Identity Agent, `--working-project <project-id>` fixes their Project and `--no-project` fixes the Agent's Workspace. These choices stay unchanged when the Agent's Default Project changes. Omitting both on create fixes the Agent's current Default Project once. A pinned Session or Project Agent keeps its own Project. Project ids come from `vbot project list`.

`--model <provider/model>` and `--thinking-effort <level>` override only this automation's Runs, including Runs in a pinned Session; they leave the Session and Agent settings unchanged. Use an effort supported by the selected Model. Omit these flags on create to inherit the Session or Agent settings. On update, `--clear-model` and `--clear-thinking-effort` restore inheritance individually; changing one leaves the other unchanged.

`--deliver` says where each Run's final answer goes: `app` shows the Run's Session as unread in vBot and notifies the user, `chat` sends it to a Channel chat named by `--channel` (an id from `vbot channel list`, a Channel of the job's Agent) and `--chat` (such as one of the Channel's `allowed_chat_ids`), optionally into `--thread`, and `none`, the default on create, leaves it in the Run's Session. A Run that answers exactly `[SILENT]` delivers nothing, so a prompt can say to stay silent when there is nothing to report. From the second failure in a row, failures are reported the same way; `none` reports nothing. On update, `--deliver chat` needs `--channel` and `--chat` again. Project Agents cannot deliver to a chat.

`--watch` makes a `--cron` or `--every` job check something before each Run, without a Model, and start the Run only when the output changed since the last check: an `http://` or `https://` address is read as a page (its main text), anything else runs as a command in the host shell (PowerShell on Windows, bash elsewhere) in the job's Working Project directory or Workspace, including a pinned Session's context. The first check records the output without a Run; the Run receives what changed. A failing check counts like a failed Run. `--watch-runs always` starts the Run at every due time instead, with the output and any change. `--clear-watch` removes the watch.

Chat destinations stay bound to the platform selected when they were saved. After a Channel platform change, select the job's future destination again with `update --channel ... --chat ...`. To deliver retained messages blocked by a changed or unknown platform, use `retry-delivery` with the selected `--channel` and `--chat`; this also works for completed jobs and leaves other messages and the job's future destination unchanged. Without destination flags, `retry-delivery` retries the original targets, including uncertain sends: check the chat first so a message already there is not sent twice.

Write self-contained prompts stating the work, relevant constraints and expected report. Pass a long or multiline prompt with `--file <path>` instead of `--prompt`; the file is read on the CLI's computer. A Project-targeted job can block Project removal; retarget or delete it first.

For these examples, replace `<agent>` with the requested Agent's id or address, and `<job-id>` with the created job's id. `--deliver app` makes the reports reach the user in vBot.

```bash
vbot automation create <agent> --name "Morning news" --prompt "Check the news and report relevant changes" --cron "0 9 * * *" --deliver app
vbot automation create <agent> --prompt "Check the build and report a changed result; answer exactly [SILENT] when nothing changed" --every 15 --repeat 4 --deliver app
vbot automation update <job-id> --status paused
```
