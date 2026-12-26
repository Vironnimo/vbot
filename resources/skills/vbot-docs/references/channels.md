# Messaging Channels

A Channel connects one Identity Agent to a messaging platform, including platforms supplied by Extensions. Project Agents cannot own Channels.

## Set up Telegram

1. Run `vbot channel telegram setup` to connect or create a bot. Add `--agent <agent-id>` when the user named the answering Agent or wants to reach you and you are a Chat Agent. Otherwise leave the choice to the setup form.
2. Ask the user to open Telegram setup in this Session in vBot. They enter the token in the protected field, follow the Telegram link and confirm access. Never ask for a token or pairing link in a message.
3. If the user needs a new bot, they can send `/newbot` to `@BotFather` or use `Create a bot` when offered. With `Create a bot` the existing bot can retrieve and replace tokens for bots it creates. Enabling this permission lasts beyond cancellation. The user opens the link with an account already allowed to chat privately with that bot and keeps the suggested username in Telegram so vBot can match the new bot.
4. After the user acts, check `vbot channel telegram status <setup-id>`. At `done` check `vbot channel status <channel-id>`. Only a message and reply prove delivery. To stop a pending setup, use `vbot channel telegram cancel <setup-id>`.

### Existing bots

Each bot serves one Channel because Telegram delivers its messages to one receiver. Repeat setup for each additional bot. For another Agent to send to specific chats through the same bot, the user can grant access in Settings > Integrations > Channels > Additional agents.

- To replace a token for the same bot, run `vbot channel telegram rotate <channel-id>`.
- To add one person, run `vbot channel telegram invite <channel-id>`. Add `--group` for a group. For both invitations and token changes, direct the user to Telegram setup in this Session as above.
- To remove access for one chat, find its exact id with `vbot channel telegram chats <channel-id>` and run `vbot channel telegram revoke <channel-id> <chat-id>`. This also removes additional Agents' grants for that chat.

### Telegram groups and troubleshooting

For a group where the bot reacts to its name, wake words or `--observe-unaddressed true`, the bot must receive plain group messages. The user sends `/setprivacy` to BotFather, chooses the bot and `Disable`, then removes the bot from the group and adds it again. A bot that is a group administrator receives all messages anyway.

Once the relevant people have written in the group, check the roles with `vbot channel access <channel-id> --group <group-id>`. Set the user's own account with `vbot channel identity <channel-id> --user <telegram-user-id>` only when requested.

When a group becomes a supergroup, its chat id changes; vBot moves the allowlist entry itself.

- No reply in a direct chat: check `channel status` for a failure or a denied chat; when neither explains it, check the Agent's effective Model and the logs.
- The bot ignores its name or plain group messages: privacy mode is still on, or the text matched no wake word. Test with a command addressed to the bot.
- Group commands are ignored: they need the sender's `admin` role; check `channel identity` and `channel access`.

## General Channel commands

Read `channel list` for the saved configuration and `channel status <channel-id>` for the connection before you change an existing Channel, and use its exact id.

```bash
vbot channel add <channel-id> --platform <platform-id> --agent <agent-id> [--token-stdin | --token-env <ENV_VAR>] [--settings-file <path>] [--dm-scope <scope>] [--allow <chat-id>...] [--disabled] [group flags]
vbot channel list
vbot channel status <channel-id>
vbot channel update <channel-id> [--platform ...] [--agent ...] [--token-env ...] [--settings-file <path>] [--dm-scope ...] [--allow <chat-id>...] [--enabled true|false] [group flags]
vbot channel token set <channel-id> --stdin [--slot bot|app]
vbot channel identity <channel-id> [--user <platform-user-id>]
vbot channel access <channel-id> [--group <group-id>]
vbot channel member-tools set <channel-id> <mode> [--tool <name>]... [--group <group-id>]
vbot channel admin grant <channel-id> --group <group-id> --user <platform-user-id>
vbot channel admin revoke <channel-id> --group <group-id> --user <platform-user-id>
vbot channel enable <channel-id>
vbot channel disable <channel-id>
vbot channel remove <channel-id>
```

## Extension platforms

`vbot channel list` also prints the available platform ids, labels and `settings_schema` from the current platform catalog. To configure an Extension platform, read its schema and declared usage guide, write the non-secret settings as a JSON object, then run `vbot channel add <channel-id> --platform <returned-platform-id> --agent <agent-id> --settings-file <path>` with the requested access flags. Token flags are required only when that platform uses the standard token credential; follow its guide for other credential references.

Read named, non-secret fields with `vbot channel settings <channel-id> <field>... --json`. If `omitted` is nonzero, the result is incomplete. On update, `--settings-file` replaces all platform settings, so include every value to keep or pass `{}` to clear them. When a platform's Extension is disabled or unavailable, the saved Channel stays configured but cannot connect; restore the platform before expecting it to run.

## Tokens for other platforms

- Create a Channel with `--token-stdin` and pipe the token in: vBot saves it in the Secret Store and starts the Channel without a server restart. `channel token set <channel-id> --stdin` replaces it later and restarts only that Channel when the token changed. Never pass the token as an argument.
- `--token-env <ENV_VAR>` instead reads the token from a variable that already exists in the server's process environment. Such a variable wins over the stored token: `token set` then reports `applied=no` and restarts nothing.
- `add`, `update`, `enable`, `disable` and `token set` print the saved state. The platform can reject a token after the command returned, so check `channel status`: `failed=yes` with a token failure means the token is missing, malformed or rejected; replace it with `token set`.

## Allowed chats

- An empty `--allow`, also an omitted one on `add`, denies every inbound chat. On `update`, `--allow` replaces the whole list: pass every id that stays allowed.
- For Telegram, use the invitation above. For other platforms, have the user send the bot a message, then read the denied chat's id from `channel status` and allow it with `update --allow`. The denied list holds the last 20 chats and is cleared when the Channel restarts, which every `channel update` does.
- Telegram entries are chat ids: direct chats positive, groups negative (`-100123456789`). Discord entries are channel or thread ids, not server ids, and the bot needs the Message Content Intent in the Discord Developer Portal. Slack and Mattermost entries are conversation ids, not user, team or workspace ids. Email entries are sender addresses. Keep ids as strings.
- `--dm-scope` decides which direct messages share a Session: `per_conversation` (default), `main`, `per_peer` or `per_account_channel_peer`.

## Groups

- `--response-mode mention` answers group messages addressed to the bot, `all` every allowed message. `--mention-pattern <pattern>...` replaces the list of extra wake words; the flag without values clears it. `--observe-unaddressed true` lets the Agent read group messages it does not answer.
- Group members are `admin` or `member`. Members use the Channel’s member Tool selection unless their group overrides it. Every selection is limited by the Agent’s own Tool access. Use `vbot channel member-tools set` for the Channel default, or add `--group <group-id>` for one group. Choose `all`, `none`, or `selected` with a repeated `--tool <name>` for each Tool to keep. `inherit` clears that override, restoring the Channel default for a group or the built-in selection for the Channel.
- Admins keep the Agent's full Tool access; group Commands and Run buttons require an admin. Added access applies to new messages; removed access applies before the next Tool call of queued or active Runs.
- `channel identity <channel-id> --user <user-id>` names the user's own account on the platform, from a participant vBot has seen; it is an admin in every group and cannot be demoted. `vbot channel access <channel-id>` lists known groups. Add `--group <group-id>` to inspect that group's participants and roles. `admin grant` and `admin revoke` change one user without restarting the Channel.

```bash
vbot channel add dc-main --platform discord --agent assistant --token-env DISCORD_BOT_TOKEN --allow 123456789012345678
vbot channel admin grant tg-main --group -100123456789 --user 51
```

## WhatsApp: the user's account, self chat only

WhatsApp links vBot as a device of the user's existing account and needs Node.js 22 or newer and npm on the vBot server. Create it without a token and with `--allow self`; it is saved disabled. Only the user's own chat with themself, `self`, can start Runs and receive replies. WhatsApp can restrict such unofficial connections; do not call it a Business API bot or promise that an account qualifies.

```bash
vbot channel add wa-main --platform whatsapp --agent assistant --allow self
vbot channel whatsapp setup wa-main
vbot channel whatsapp status wa-main
vbot channel whatsapp pair wa-main
```

Setup runs in the background: repeat `whatsapp status` until it reports `installed: True`, and on a failure follow its error before retrying. Then pair: the user opens Settings > Channels in vBot and scans the QR code in WhatsApp under Settings > Linked devices > Link a device. Never copy the QR code or device credentials into the chat or logs. `state: connected` confirms the link; only a message in the self chat and its answer prove delivery. After `logged_out`, `whatsapp pair <channel-id> --reset` requests a new QR code. Pairing again does not remove the old device in WhatsApp; the user removes it there.

If status reports `account_choice`, vBot is holding the previous conversation and its pending replies. `legacy: True` means the saved history has no recorded account. Use `vbot channel whatsapp account <channel-id> separate --confirmation <confirmation>` to start a separate conversation. Use `transfer` only when the user wants this linked account to take over the held history and receive its pending replies. Copy the confirmation from the current WhatsApp status.

## Slack and Mattermost

Slack needs a bot token and a separate Socket Mode app token. Without saved tokens, create the Channel disabled, save each token from stdin, then enable it:

```bash
vbot channel add slack-main --platform slack --agent assistant --token-env SLACK_BOT_TOKEN --app-token-env SLACK_APP_TOKEN --disabled
vbot channel token set slack-main --stdin
vbot channel token set slack-main --slot app --stdin
vbot channel enable slack-main
```

The Slack app needs Socket Mode with an app-level token with `connections:write`; the bot scopes `chat:write`, `files:read`, `files:write` and the `read` and `history` scopes for `channels`, `groups`, `im` and `mpim`; the events `message.channels`, `message.groups`, `message.im` and `message.mpim`; and the App Home Messages tab. An `app_mention` subscription alone is not enough. The user reinstalls the app after a scope change and invites the bot to each channel.

Mattermost needs `--server-url <https://server[/subpath]>`, without `/api/v4`, credentials, query or fragment, and a bot token through `--token-stdin` or `--token-env`. When the bot cannot connect or sees no messages, the server administrator enables bot accounts and adds the bot to the teams and channels.

For both, `channel status` also reports `connected`; `running=yes` alone means only that the listener started. In groups set to `mention`, also in threads, the bot answers only when mentioned or woken by a pattern. A thread shares its parent conversation's Session. They support text and files, but no buttons, typing indicators, missed-message history or quoted-message content. Disable a running Channel and wait until it stopped before you remove it.

## Email

An email Channel reads one mail account over IMAP and sends over SMTP; the password is its token. Most providers need an app password, which the user creates in the account's security settings: Gmail requires 2-step verification for it; GMX and web.de also need IMAP access switched on in the mailbox settings. Outlook.com and Microsoft 365 accept only OAuth2 sign-in, which vBot does not support.

```bash
vbot channel add mail-main --platform email --agent assistant --email-address bot@example.com --imap-host imap.example.com --smtp-host smtp.example.com --trusted-authserv-id mx.example.com --allow user@example.com --token-stdin
```

Gmail uses `imap.gmail.com` and `smtp.gmail.com` (port 465), web.de `imap.web.de` and `smtp.web.de` (port 587). SMTP security defaults to SSL on port 465 and STARTTLS otherwise.

Set the account's hosts and addresses instead of the example values. Set `--trusted-authserv-id` to the receiving server's Authentication-Results names confirmed by its administrator; that server needs to strip forged results claiming those names. Do not infer trusted names from an untrusted mail. An empty list authenticates no sender, including on an existing Channel; `channel update <channel-id> --trusted-authserv-id` clears the list.

Each allowed address gets its own conversation. vBot answers a mail only when a trusted receiving server verified the sender's domain (DKIM or DMARC); this proves the domain, not the individual mailbox's identity. An allowed sender whose mail was not verified appears among the denied chats in `channel status`. `--require-sender-authentication false` turns this check off for a server that does not verify senders. Mails from other senders, automatic replies and mailing lists start no conversation; Automations with an email trigger can act on them. The listener opens folders read-only and starts with mail received after the Channel first connects. `--email-folder INBOX <folder>...` watches further folders. Replies thread under the mail they answer. To send a separate email to any address, the Agent needs mailbox access and the `himalaya` Skill in a local Session.

To grant the owning Agent full mailbox access on an enabled Email Channel, use `vbot channel update <channel-id> --mailbox-access`. Use `--no-mailbox-access` to revoke it. The grant is off by default and independent of the allowed senders. Grant it only to a trusted Agent. A local Shell command requesting mailbox access can use the passwords of all its granted accounts. Changing the Agent, address, login, server connection settings or credential reference clears the grant unless you explicitly include `--mailbox-access`. With a restricted Run, changing the grant or enabling a Channel that has one asks the user for approval.
