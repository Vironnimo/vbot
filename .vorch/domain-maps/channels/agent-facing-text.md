# Channels Agent-facing text

Reasons for interaction Run notes, group Tool-access refusals and the labels and notices in inbound Channel content. Rules for this file: `.vorch/workflows/domain-map-workflow.md` -> Agent-facing text.

The Run note of a reserved Run-button tap (`_format_interaction_note` in `_conversation_content.py`) reaches the Agent as the internal prompt of that Run. Button labels/data and checklist labels/ids are JSON-quoted with escaped angle brackets; quotes, line breaks and tags stay inside the data record. Group taps retain the ingress sender's attributed role. Coverage: `tests/core/channels/test_engine_interactions.py`.

| Text | Reason |
|---|---|
| `A button on your message was tapped.` | Identifies the event and the Agent's sent message without treating every other button as a requested action. |
| `Tapped button:` with a JSON record containing `label` and `data` | Names the selected action while keeping message-authored values separate from the kernel's instructions. The wire callback identifies the label even when two buttons share the same public data. Only public data appears in the note, including as fallback for a missing label. |
| `Current buttons on the message (top to bottom, left to right):` | Preserves keyboard order and state for interpreting the tapped action; each label/data pair remains a quoted record. |
| `Carry out the tapped action, then confirm in this chat.` | Restricts a generic tap to the chosen action, including an extra button beside a checklist; the other buttons and checklist state are context, not additional requests. |
| `The checklist you sent to this chat was submitted.` | Replaces the generic tap header for the done button, so the Agent knows the checklist it sent earlier is meant, not a new request. |
| `Checklist items changed since you sent it:` with `- checked: {"label": "<label>", "id": "<id>"}` / `- unchecked: ...` lines, then `Unchanged items: <n>.` | Only the delta, by the Agent's own ids: applying full keyboard state overwrote changes made elsewhere since sending (the former Gusto Skill re-asserted every item). JSON quoting preserves each value without letting it alter the note's structure. The count lets the Agent confirm without listing everything. |
| `No checklist item changed since you sent it (<n> items).` | Says that nothing needs saving, so the Agent does not rewrite every item. |
| `Act on these changes, then confirm in this chat.` / `Confirm in this chat.` | On checklist submission, apply only its changes and confirm in the chat; without it Agents save silently or ask whether to save. |
| `Other buttons on the message:` | Keeps the Agent's own extra buttons visible as quoted label/data records when the checklist hides its item and done buttons. |

## Group Tool-access refusal

| Text | Reason |
|---|---|
| `Tool access denied for this group request.` | Identifies the request's group authority as the refusal, including a revoked admin and a policy changed after ingress; calling every refusal a current member role was inaccurate after a role grant. |
| `Allowed by group access: <Tool names>.` | Names the visible registered Tools within both the admitted and live group ceilings so the Agent can choose permitted work. The app name covers its deferred actions without listing hidden registry names. Agent permissions still apply. |
| `No Tools are allowed by group access.` | Makes an empty intersection explicit instead of suggesting a different Tool call when the request has no permitted task Tools. |

## Discord content

| Text | Reason |
|---|---|
| `[quoted-message]` with a JSON record | Identifies which earlier message a DM reply selects and who wrote it, separating the quoted text from the current request. |
| `[poll]` with a JSON record | Keeps each available vote count beside its option and marks whether the result is final and multiple selections are allowed. A changing tally need not be the final outcome. |
| `[stickers]` with a JSON list | Preserves the order and names on messages where stickers alone can convey the choice. |

## WhatsApp content

| Text | Reason |
|---|---|
| `[location]` with a JSON record | Preserves the supplied coordinates, name and address without looking up or tracking the location. |
| `[quoted-message]` with a JSON string or record | Separates the selected text, document or pin from the user's current instruction. A filename can identify the selected document even without a caption. |

## Inbound attachments

| Text | Reason |
|---|---|
| `[Unavailable attachments by position: 1, 3]` | Names missing items without exposing unchecked filenames. The Agent can distinguish the surviving files from the original set even when only a caption remains. |

## Telegram content

| Text | Reason |
|---|---|
| `[name](tg://user?id=...)` | Associates the mentioned Telegram account with its exact visible name even when several people have the same name. |
| `[Telegram forward]` with a JSON record | Distinguishes the supplied origin and quoted content from the forwarding sender's own words and authority. |
| `[Telegram URL buttons]` with JSON label and URL pairs, or `url_buttons` inside a forward | Associates each caption with its link even if the same targets appear in a different order. A label that looks like a Command stays quoted data. |
| `[Telegram link preview settings]` with a JSON record, or `link_preview_options` inside a forward | A sender can select one of several links or disable previews. The settings describe the choice without claiming a card was displayed. |
| `[location shared]` with a JSON record for venues | A comma in the venue title or address would otherwise obscure which text belongs to the address. |
| `[Telegram media]` with a JSON record | Carries the title and performer separately from the sender and filename, or the chosen video position separately from the full clip. |

## HTML mail

| Text | Reason |
|---|---|
| `[invalid number]` | A malformed number field has no usable value. Copying its raw text can invent an order quantity. |
| `[x]` and `[ ]` for radio buttons | The option labels alone leave the Agent unable to distinguish the selected option or tell when none was marked. |

## Header-only mail

| Text | Reason |
|---|---|
| `(This mail is larger than 50 MB; vBot read only its headers.)` | Both conversation and Automation receive a header-only notice rather than an apparently empty mail when the fetch limit applies. |
| `(The mail server repeatedly returned less data than announced. Only the headers are available.)` | Distinguishes inconsistent IMAP sizes from the size limit. The Agent cannot rely on partial text or attachments, and the server's size can be an estimate. |
