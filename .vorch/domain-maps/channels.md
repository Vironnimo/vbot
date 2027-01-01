# Channels

Messaging-platform accessors: configuration, adapters, outbound delivery and inbound routing into normal Agent Sessions.

Author SDK: `vbot_extension_sdk.channels` (`sdk/python/README.md` in the repository).

## Overview

A Channel is an Accessor. `ChannelService` (`core/channels/channels.py`) owns configuration, state, enabled adapter lifecycles and outbound delivery. It shares platform registration between built-ins and Extensions. The service manages one `ChannelConversationEngine` per started Channel across reconnects with unchanged configuration and owner.

Put conversation behavior shared by platforms in the engine (`engine.py`). It owns admission, routing, Command scheduling and projection, the per-conversation FIFO and reply relay. It uses `TriggerService` and the shared Session and attachment stores. Pass the engine's internal helpers their dependencies directly, never the engine itself. Chat's `CommandDispatcher` owns Command workflows. `ChatRunManager` owns active and waiting-work capacity. Keep Provider behavior, Model fallback and Chat loop semantics outside Channels.

Adapters own platform I/O. They classify direct and group conversations, supply sender, addressing and thread facts, and convert opaque platform payloads to canonical content blocks through `ConversationTransport`. The engine imports no platform libraries. It decides whether to respond and where to route a message.

## Terms

### Conversation anchor and pointer ("Wegweiser")
A conversation's anchor is its stable derived Session id. Its pointer selects the current Session, defaulting to the anchor (`channels/conversation-routing.md` -> Session routing).

## Data Model

- `ChannelConfig` lives in the Generation 1 document `<data_dir>/channels/<channel-id>/channel.json` (`json-documents.md`). File validation, construction and saves share schema checks and normalization. RPC and CLI use the validators exported by `core.channels`. Reads never migrate configuration or permissions. Platform identifiers and settings remain readable without their Extension. `ChannelService` validates platform settings.
- `allowed_chat_ids` gates inbound chats. An empty or missing list denies them all. Use platform conversation ids, lowercased sender addresses for email and only `self` for WhatsApp. With the appropriate Tool, the assigned Agent can send to supported chat targets. WhatsApp remains self-only in both directions. Additional Telegram Agents are limited to their granted chats. The assigned Agent and these grantees are live references during Identity Agent rename (`channels/config-lifecycle.md`).
- Never store credential values in `ChannelConfig`, return them to callers or log them. Runtime injects the credential resolver. Adapters must not read `os.environ` themselves.
- `ChannelStateStore` owns canonical `<data_dir>/channels.db` (`state.py`, schema and kernel declaration in `_state_schema.py`). The registry holds platform, self identity and conversation owner. Conversation pointers, conversation kinds, group participants and admins live here. Validate kinds in the owner. Routing, access and reply rows cascade on registry deletion. The independent observation inbox preserves accepted context even when the transport is deleted.
- Late writes to registry-dependent state after deletion must fail with `ChannelNotFoundError`. Include new platform-specific state in the atomic reset at `ChannelStateStore.bind_platform` (`test_channels_platform_change.py`). A returning main Agent may resume only its own selections, subject to current access, identity, account and Session generation.
- The Sessions domain owns the history and metadata store. Channels defines `source_channel_id`, `platform`, `platform_conv_id` and `last_reply_target {channel_id, platform_target, thread_id?, platform?}`. WebUI browsing and `session.link_channel` rely on these keys. Linking writes them without appending a reply-surface note. Completion relays and messenger Tool fallback use the last target. An exact-origin Telegram reply can change that target while preserving the source identity.

## Interfaces

- Use `ChannelService` for config changes, adapter status, `send` and `ensure_outbound_session`. The latter follows the conversation pointer and creates a missing Session with routing metadata. Config and Channel state share the `channels.db` pool. Session operations use the Session database pool (`channels/conversation-routing.md` -> Session routing). Keep persistence off the Event Loop. Synchronous config reads use `ChannelStorage`'s published snapshot.
- Channel routing must fail with `DatabaseUnavailableError` on a closed Channel or Session database before sending, binding or creating anything. Record the selected generation on first use. Hold the Session write lock to keep notes ordered around open Tool cycles.
- After platform access checks, `should_respond` admits direct conversations regardless of group mode. Groups use the engine's addressing and role checks (`channels/groups.md`). Match the reply or tap to its authorized origin, including the current grant and Session generation when queued work starts.
- Session anchors are stable across routing, WebUI browsing and linking. Sessions are per Agent. Never split a derived id to infer its Channel: two Channels can produce the same anchor. Check ownership and preserve the winner's Session (`channels/conversation-routing.md` -> Session routing).
- Ordinary Channel input starts `RunKind.CHANNEL` work with a Chat-owned `ReplySurface` or steers the active Run. For an explicit messenger Tool call, the Run's runtime target and thread take priority over later changes to `last_reply_target`. Background Runs can relay to a Channel without changing their Run kind (`channels/reply-delivery.md`).
- A failed adapter send raises `ChannelError`. Mark `possibly_delivered` unless no part could have reached the platform. Mark `retryable` only for transient failures known to have sent nothing. The messenger Tools and Run-button binding depend on that distinction.
- Cron binds `InboundMailSink` (`core/channels/mail.py`) through `ChannelService.set_mail_sink` for mail no email conversation takes (`channels/email.md`).

## Interactive messages

Use `core/extensions/interactions.py` for neutral buttons and taps. The engine admits Telegram Extension taps after access checks. Handlers run outside the conversation FIFO without starting a Run (`channels/interactive-messages.md`, `extensions/capabilities.md`).

## Conventions

- Use the shared outbound text splitter and inbound attachment classification in every adapter (`channels/adapter-io.md`).
- The conversation FIFO orders admission. Reserve waiting-work capacity for each queued candidate before downloading media. Immediate Commands consume none (`channels/conversation-routing.md`).
- Keep contextual notes and routing metadata with the canonical Session. Never create a parallel transcript or a separate mutable reply surface. The relay projects the final answer automatically. Preserve a complete answer even on a later failure or cancellation, and a partial answer on interruption. A Silent answer sends nothing. Never relay commentary, Tool results, Reasoning or intermediate events as the answer (`channels/reply-delivery.md` -> Run relay).
- Explicit actions and files use `telegram` for Telegram and `channel_send` for other messengers (`tools/channel_send.md`). Email Channels can grant full mailbox access through the `himalaya` Skill and local Shell Tool. Tool registration and the System Prompt follow enabled Channel configurations, independent of adapter liveness (`runtime/hot-reload.md`). Sending through an unavailable Channel is an ordinary Tool failure.
- Routine routing stays silent. Channel service, engine, adapter and `channel.identity.set` / `channel.admin.*` RPC logs identify conversations only by Channel id, kinds and counts. Exclude external chat, user, thread and message ids, group scopes, display names and derived Session ids at every level. For pseudonymization in other owners' logs see `logging.md`.

## Constraints & Gotchas

- Validate Channel ids at `_normalize_channel_id` for storage and service calls, including hand-edited configuration. Only bare slugs matching `^[A-Za-z0-9][A-Za-z0-9_-]*$` are safe. `delete_channel` recursively removes that directory, so separators and `..` must never reach storage. Reserved device names: `.vorch/PROJECT.md` -> Object IDs.
- Validate the full Agent id slug on config load. Every inbound message can use that id in Session paths.

## Agent-facing text

Channels owns interaction Run notes (`_format_interaction_note` in `_conversation_content.py`), group Tool-access refusals (`_conversation_access.py`), missing attachment notices and adapter text for structured or quoted messages (Discord, WhatsApp, Telegram and email). Before editing these texts, read `channels/agent-facing-text.md` and update the reason for each sentence you change, add or remove.

## References

Read these only when your task matches - not by default.

- Channel CRUD and snapshots, Telegram setup, platform registration and reset, credentials, Agent changes or rename, engine lifetime, adapter supervision and health logging -> `channels/config-lifecycle.md`
- Session routing, anchor encoding, conversation pointers, database workers, FIFO capacity, ingress, Commands, `/new` navigation and chat-id migration -> `channels/conversation-routing.md`
- Changing group response gating, group roles and access, the group Tool ceiling, or observed or quoted context -> `channels/groups.md`
- Changing how Run answers and other replies reach the platform: Run relay, owed replies and restart recovery, reply threading, send retries or `possibly_delivered` -> `channels/reply-delivery.md`
- Buttons, durable Run-button bindings, one-shot claims or reserved tap prefixes (`run` for Agent wake-ups, `chk` for checklist toggles) -> `channels/interactive-messages.md`
- Changing Slack Socket Mode, Mattermost, WhatsApp pairing/bridge, their shared transport I/O, or the socket receipt window -> `channels/network-platforms.md`
- Changing the Discord Gateway adapter (message-content intent, history backfill, thread routing, attachments, typing, replies, send limits) -> `channels/discord.md`
- Changing the Telegram adapter (setup links, polling and its inbox, update parsing, media ingestion, typing indicator, button-tap completion, Telegram send behavior) -> `channels/telegram.md`
- Adapter transport, file payloads, outbound text splitting or inbound attachment classification -> `channels/adapter-io.md`
- Changing the email adapter: IMAP watermarks, mail routing and sender authentication, full mailbox access, the inbound mail sink, SMTP sends and threading -> `channels/email.md`
- Choosing how to surface information to the Model (notes vs reminders vs quoted context) -> `model-communication.md`
