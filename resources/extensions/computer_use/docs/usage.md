# Computer Use setup

The `computer_use` Extension lets an Agent operate the selected Computer's Windows desktop with the user's real mouse and keyboard. The Computer can be the vBot server or a connected Desktop app sharing Computer Use; it needs a signed-in Windows desktop. Its three Tools are `computer` (screenshots, zoom, clicks, typing, keys), `computer_batch` (several actions in one call) and `computer_apps` (list apps and displays, bring an app to the front, request approval, hand the computer back). An Agent with All Tools has them; for a selection, enable them in the Agent's Tool settings. A Project Agent also needs them in the Project's `--allowed-tools` and its Tool override. The Extension's `computer-use` Skill teaches how to work with them.

By default, an Agent with these Tools operates every application without asking. The Extension setting `ask_per_app` ("Ask before each app") makes the user approve applications per Session instead: the Agent asks with `computer_apps` `request`, the user answers in the vBot app's request dialog, and the Agent waits up to five minutes. In that mode, screenshots show unapproved apps as gray boxes, input goes only to approved apps, and approvals end 30 minutes after the Session's last Computer Use call or when the server restarts or the Extension reloads. Applications running as administrator receive no input in either mode.

While an Agent controls the desktop, an orange frame lines the screens, from its first desktop call until it hands the computer back with `computer_apps` `release`, its reply ends, or two minutes pass without a call. The user stops it at any time with the Stop control in the Chat composer or by pressing Esc twice within 600 ms; the Agent cannot take the computer again until the user's next message. Input already delivered cannot be undone.

Inspect the configuration with `vbot extensions show computer_use`; set the per-app approval switch with `vbot extensions set computer_use ask_per_app true` or `false`, as requested by the user. These CLI commands configure desktop access; desktop actions themselves use the Computer Use Tools.

## Inspect or stop desktop control

Read the active controls, then use the intended Computer's `control_id` to stop it when the user asks:

```bash
vbot extensions run computer_use control --action status
vbot extensions run computer_use control --action stop --control-id <control-id>
```

When the result includes `controls`, select the entry by `computer_id` or `computer_name`; the top-level fields summarize only one Computer. An entry with `active: false` has no active control to stop. Read the returned `active` and `stopping` state after stopping; an in-flight action may still be finishing.

## Relay an access response

`respond` relays the user's answer to a pending access request shown by vBot:

```bash
vbot extensions run computer_use respond --help
vbot extensions run computer_use respond --stdin
```

Pipe a JSON object into the second command with the pending request's id and the user's decision, for example `{"request_id":"<request-id>","response":{"action":"decline"}}`; the accepted actions are `accept`, `decline` and `cancel`. An Agent does not approve its own access request. A request that no longer exists cannot be answered; check the current request dialog instead of replaying the old id.
