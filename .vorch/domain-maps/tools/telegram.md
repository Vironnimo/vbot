# Telegram Tool

Agent actions through a configured Telegram Channel. Channel authorization, message delivery and interaction routing live in `channels/telegram.md` and `channels/interactive-messages.md`.

## Delivery and access

`core/tools/telegram.py` registers a single Tool per platform. The Definition Profile is absent for Project Agents, disabled Channels and Identity Agents without ownership or an explicit chat grant. A shared-only profile omits pin and topic management. A mixed profile shows the union and checks the selected Channel on every action. Neither profile embeds individual chat or bot IDs.

`_telegram_arguments.py` owns Telegram's call schema and per-action validation. Shared Channel helpers handle file preflight, local paths, MEDIA markers, buttons, checklists and outbound Notes. `list` and action results return Telegram chat, topic and message IDs as integers, including confirmed messages and the actual topic when present. Channel IDs remain strings. A failure after confirmation names the known IDs and tells the Agent not to repeat the action unless the user says it did not arrive. Every refusal before dispatch starts with `Nothing was sent or changed.`, including Bot API request checks raised as `ChannelConfigError`. A failed Note never turns a confirmed action into a failed send.

The default bot is the Telegram Run's own Channel, otherwise the only enabled one for this Agent. A `channel_id` (or `channel`) of `telegram` that names none of the Agent's Channels counts as omitted; another unknown id is refused with the Agent's Channel ids. `list` ignores `chat_id` and `topic_id`, and actions on one message ignore `topic_id`, since a Telegram message id is unique in its chat; other fields an action does not use are refused. A stale current Channel or revoked default destination fails closed. Within a Channel, the current Run target precedes the Session's matching last target, then a single configured chat. Giving a chat explicitly resets topic inheritance. Only a matching current Run supplies an implicit reaction or quote target. A mutating action on a message or topic needs its explicit ID. An edit accepts replacement buttons alone or alongside text or a caption. Their Run buttons route to the editing Session in the message's recorded topic.

`ChannelService.telegram_action` checks the active bot, saved configuration, sender and source and destination grants immediately before dispatch. The Session generation and Agent creation identity bind new message routes and Run buttons. Editing and deleting require a retained receipt for this bot and an origin still owned by that Agent. The main Agent alone can manage pins and topics. Unlike an explicit Telegram Tool action, automatic text delivery continues through the ordinary Channel relay. See `channels/telegram.md`, `channels/interactive-messages.md`, `channels/reply-delivery.md` and `tools/access-policy.md`.

Coverage lives in `tests/core/tools/test_telegram_delivery.py` for dispatch and permissions, `tests/core/channels/test_telegram_delivery.py` for real service authorization and `tests/core/channels/test_telegram_actions.py` for Bot API calls.

## Agent-facing text

| Text or field | Reason |
|---|---|
| `Your normal reply is delivered automatically.` | Avoids sending the answer twice. |
| `When someone replies to a message you sent or taps its run button, the input comes back to this Session.` | Tells the Agent where follow-up input will go, including a send from the WebUI, without the internal term Identity Session. |
| `action`: `list shows your Telegram Channels, chats and the current message ID.` | The Agent can discover the current bot, granted chats and incoming message before an explicit target is needed. |
| `channel_id`, `chat_id`, `topic_id`, `from_chat_id`, `message_id` | Name the scope and omission rules so an explicit cross-chat delivery cannot silently inherit the old topic. The edit and delete ownership limit (`messages you sent`) explains why an arbitrary message ID is insufficient. |
| `file_paths`, `media_type`, `text`, `caption`, `parse_mode` | Preserve the known-path shortcut from the earlier evaluation and tell the Agent when Telegram uses a caption, explicit format or specialized file delivery. Empty caption is an intentional removal. |
| `reply_to_message_id`, `quote`, `emoji`, `silent` | Separate explicit replies from ordinary sends. Only the exact excerpt can be quoted. The empty emoji removes a reaction, an omitted emoji never does. |
| `buttons`, `checklist`, `done_label` | Preserve the built-in checklist and callback behavior. The labels distinguish local toggles from waking the Agent, say that other prefixes do nothing without an Extension, identify changed items by stable ID and give the byte limits. The English default needs an explicit localized replacement. The album keyboard requires a separate text message. |
| `question`, `options`, `anonymous`, `multiple_answers`, `correct_option_ids`, `poll_explanation` | `options` declares Telegram's 2 to 12 answers. A normal poll is anonymous by default. Correct indices are zero-based and turn it into a quiz. This avoids wrong answers or accidental public voting. |
| `topic_name` | Distinguishes the new name from the ID of an existing topic. |
| `To edit a message, supply text, caption or buttons.` | Identifies the editable parts when the call specifies only the message. |
| `For a buttons-only edit, omit parse_mode.` | Formatting requires text or a caption. Omitting it permits replacing the keyboard alone. |
| `Nothing was sent or changed.` | The handler states the outcome once, including for shared file and keyboard validation errors. |
| `For a regular poll, omit poll_explanation.` / `For a quiz, supply correct_option_ids.` | An explanation belongs to a quiz. Distinguishes a missing quiz answer from the line-break limit. |
| `text "<…>" is a stand-in.` / `To send without text, call telegram with` | Keeps placeholders out of sends and edits. The files-only correction keeps the destination, reply and delivery options. A keyboard can require text, so no files-only call is suggested with buttons. |
| `Invalid Telegram IDs were omitted.` | Opaque Channel settings must not turn into guessed Telegram destinations. The other usable IDs remain available. |
| Confirmed IDs and uncertain-delivery refusal | Permit subsequent actions on the correct message and avoid replaying a send that may already be visible. The Agent cannot read the chat, so the refusal points to the user instead of checking it. A label supplied without a checklist is reported as ineffective. |

## Historical evidence from channel_send

- Fresh-Agent eval (2026-10-14, `11f150df1`): six dev Sessions, one per goal and Model (`opencode-go/deepseek-v4.1-flash`, `ollama-cloud/glm-5.3-flash`), used the normal System Prompt, Tool dispatch, Channel ingress and TelegramTransport with a recording bot client. Both Models answered ordinary text without an explicit send, sent an unchanged file into the current group topic, and split file plus checklist into two sends to an explicitly named other chat without inheriting the topic. No failed or duplicate sends; the four delivered file hashes matched the originals. Five goals met every criterion; GLM's other-chat checklist used the default English `Done` in a German conversation. Total Tool calls against the ideal (DeepSeek, GLM): text 0/0 and 0/0, current-topic file 5/1 and 3/1, other-chat file plus checklist 5/2 and 3/2. Excess calls searched/listed/read the named file; DeepSeek also called `status` once. DeepSeek's final checklist explanation implied feedback on ticking, although the Tool text says only done submits. These are observations from one run per case, not fixes or a before/after comparison. Button taps, rejection recovery, other platforms and live Telegram networking were not evaluated. Test Agents, Channels, Projects and data copies were removed.
