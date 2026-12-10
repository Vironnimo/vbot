# Telegram Tool

Agent actions through a configured Telegram Channel. Channel authorization, message delivery and interaction routing live in `channels/telegram.md` and `channels/interactive-messages.md`.

## Delivery and access

`core/tools/telegram.py` registers a single Tool per platform. The Definition Profile is absent for Project Agents, disabled Channels and Identity Agents without ownership or an explicit chat grant. A shared-only profile omits pin and topic management. A mixed profile shows the union and checks the selected Channel on every action. Neither profile embeds individual chat or bot IDs.

`_telegram_arguments.py` owns Telegram's call schema and per-action validation. Shared Channel helpers handle file preflight, local paths, MEDIA markers, buttons, checklists and outbound Notes. Agent-visible send results include the verified chat, confirmed message IDs and actual topic when present. A failure after confirmation names the known IDs and directs the Agent to check the chat without repeating the action. A failed Note never turns a confirmed action into a failed send.

The default bot is the Telegram Run's own Channel, otherwise the only enabled one for this Agent. A stale current Channel or revoked default destination fails closed. Within a Channel, the current Run target precedes the Session's matching last target, then a single configured chat. Giving a chat explicitly resets topic inheritance. Only a matching current Run supplies an implicit reaction or quote target. A mutating action on a message or topic needs its explicit ID.

`ChannelService.telegram_action` checks the active bot, saved configuration, sender and source and destination grants immediately before dispatch. The Session generation and Agent creation identity bind new message routes and Run buttons. Editing and deleting require a retained receipt for this bot and an origin still owned by that Agent. The main Agent alone can manage pins and topics. Unlike an explicit Telegram Tool action, automatic text delivery continues through the ordinary Channel relay. See `channels/telegram.md`, `channels/interactive-messages.md`, `channels/reply-delivery.md` and `tools/access-policy.md`.

Coverage lives in `tests/core/tools/test_telegram_delivery.py` for dispatch and permissions, `tests/core/channels/test_telegram_delivery.py` for real service authorization and `tests/core/channels/test_telegram_actions.py` for Bot API calls.

## Agent-facing text

| Text or field | Reason |
|---|---|
| `Normal replies are delivered automatically.` | Avoids sending the answer twice. The Agent can discover the current bot, granted chats and incoming message with list. |
| `Direct replies and run button taps return to the sending Identity Session.` | Tells the Agent where follow-up input will go, including a send from the WebUI. |
| `channel_id`, `chat_id`, `topic_id`, `from_chat_id`, `message_id` | Name the scope and omission rules so an explicit cross-chat delivery cannot silently inherit the old topic. The edit and delete ownership limit explains why an arbitrary message ID is insufficient. |
| `file_paths`, `media_type`, `text`, `caption`, `parse_mode` | Preserve the known-path shortcut from the earlier evaluation and tell the Agent when Telegram uses a caption, explicit format or specialized file delivery. Empty caption is an intentional removal. |
| `reply_to_message_id`, `quote`, `emoji`, `silent` | Separate explicit replies from ordinary sends. Only the exact excerpt can be quoted. The empty emoji removes a reaction, an omitted emoji never does. |
| `buttons`, `checklist`, `done_label` | Preserve the built-in checklist and callback behavior. The labels distinguish local toggles from waking the Agent, identify changed items by stable ID and give the byte limits. The English default needs an explicit localized replacement. The album keyboard requires a separate text message. |
| `question`, `options`, `anonymous`, `multiple_answers`, `correct_option_ids`, `poll_explanation` | A normal poll is anonymous by default. Correct indices are zero-based and turn it into a quiz. This avoids wrong answers or accidental public voting. |
| `topic_name` | Distinguishes the new name from the ID of an existing topic. |
| Confirmed IDs and uncertain-delivery refusal | Permit subsequent actions on the correct message and avoid replaying a send that may already be visible. A label supplied without a checklist is reported as ineffective. |

## Historical evidence from channel_send

- Fresh-Agent eval (2026-10-14, `11f150df1`): six dev Sessions, one per goal and Model (`opencode-go/deepseek-v4.1-flash`, `ollama-cloud/glm-5.3-flash`), used the normal System Prompt, Tool dispatch, Channel ingress and TelegramTransport with a recording bot client. Both Models answered ordinary text without an explicit send, sent an unchanged file into the current group topic, and split file plus checklist into two sends to an explicitly named other chat without inheriting the topic. No failed or duplicate sends; the four delivered file hashes matched the originals. Five goals met every criterion; GLM's other-chat checklist used the default English `Done` in a German conversation. Total Tool calls against the ideal (DeepSeek, GLM): text 0/0 and 0/0, current-topic file 5/1 and 3/1, other-chat file plus checklist 5/2 and 3/2. Excess calls searched/listed/read the named file; DeepSeek also called `status` once. DeepSeek's final checklist explanation implied feedback on ticking, although the Tool text says only done submits. These are observations from one run per case, not fixes or a before/after comparison. Button taps, rejection recovery, other platforms and live Telegram networking were not evaluated. Test Agents, Channels, Projects and data copies were removed.
