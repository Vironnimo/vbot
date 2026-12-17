# Channels

Messaging-platform accessors: configuration, adapters, outbound delivery and inbound routing into normal Agent Sessions.

Author SDK: `vbot_extension_sdk.channels` (`sdk/python/README.md` in the repository).

## Overview

A Channel routes incoming messages to an Agent and Session, starts Runs and returns replies through the platform adapter. `ChannelService` owns the channel configs and Channel state (Data Model), starts and stops adapter tasks for enabled channels, and exposes messenger actions through `telegram` and `channel_send`. Email Channels can grant full mailbox access through the `himalaya` Skill and local Shell Tool (`channels/email.md`). Channels reuse Sessions, `TriggerService`, `CommandDispatcher`, attachment storage and prompt/tool registration.

Platform-neutral conversation behavior lives in `core/channels/engine.py` (`ChannelConversationEngine`), shared by all adapters. `ChannelService` owns one engine per started Channel through its internal connection supervisor: it outlives the Channel's supervised adapter restarts and ends only with the Channel (`stop_channel`: disable, delete, a config change, `restart_channel`, shutdown), after its adapter stopped. Adapters receive the engine in their constructor, delegate to it, and attach their `ConversationTransport` in `start()`; the adapter is reduced to platform I/O. `ChatRunManager` remains the single authority for active and waiting-work capacity. The engine never imports a platform library: raw platform messages flow through it as opaque values and are converted to canonical content blocks by the adapter-supplied `ConversationTransport`.

Modules: `config.py` (configuration values, schema diagnostics), `storage.py` (`channel.json`), `state.py` (`ChannelStateStore` for `channels.db`; DDL and kernel declaration in `_state_schema.py`), `channels.py` (configuration transitions and public Service API), `_connections.py` (adapter supervision and engine lifetime), `platforms.py` (platform registry), `_delivery.py` (outbound normalization, durable Run-button binding, completion relay); `engine.py` (admission, FIFO workers and Command projection), `_conversation_replies.py` (transport connection, durable owed replies, Run relay and delivery) with routing, access, content and work values in `_conversation_routing.py`, `_conversation_access.py`, `_conversation_content.py` and `_conversation_work.py`. Owners receive their dependencies, never the engine.

## Terms

### Conversation anchor and pointer ("Wegweiser")
A platform conversation's derived Session id is its stable anchor; its pointer names the Session it currently routes to, and without a pointer the anchor itself is that Session. The pointer is Channel state, never Session metadata (`channels/conversation-routing.md`).

## Data Model

- `ChannelConfig` lives at `<data_dir>/channels/<channel-id>/channel.json`, a Generation 1 JSON document (`json-documents.md`). Group admins live in Channel state, not in the config (`channels/groups.md` -> Group access and roles). Reads never migrate configuration or permissions. Raw-file validation, config construction and saving share the same schema checks and accepted-value normalization; `core.channels` exports the validators RPC and CLI consume.
- Channel platform identifiers and platform-owned settings remain readable without their Extension; validation belongs to `ChannelService` (`channels/config-lifecycle.md`).
- `allowed_chat_ids` (strings: platform conversation ids, literal `self` for WhatsApp, lowercased sender addresses for email) gates inbound traffic. An empty or missing list denies every inbound chat. With their Tool access, the assigned Agent can reach supported chat targets through the matching messenger Tool. WhatsApp supports only `self` in either direction. Additional Telegram Agents act within their configured chat grants (`channels/telegram.md`).
- Credentials stay behind indirection: never store them in `ChannelConfig`, return them or log them. Platform fields and write-only inputs: `channels/config-lifecycle.md`.
- Channel state lives in the canonical kernel database `<data_dir>/channels.db` (`CHANNEL_DATABASE_NAME`, `channel_database_spec` in the public facade; `database.md`). All tables are STRICT and WITHOUT ROWID; code validates conversation kinds; timestamps use canonical UTC text (`core/utils/timestamps.py`), so text order is time order. Tables: the `channels` registry with platform, self identity and the active conversation owner, group access and the observation inbox (`channels/groups.md`), conversation pointers (`channels/conversation-routing.md`), Run-button bindings (`channels/interactive-messages.md`), sent-message routes `channel_telegram_outbound` (`channels/telegram.md`), owed replies (`channels/reply-delivery.md`), socket receipts and WhatsApp account routes (`channels/network-platforms.md`), the Telegram polling inbox and watermark (`channels/telegram.md`) and email watermarks and recent mails (`channels/email.md`).
- Routing/access/reply tables reference the registry with `ON DELETE CASCADE`; the observation inbox is independent so accepted context survives deleting the transport. State writes for an unregistered Channel raise `ChannelNotFoundError`, so a late save of a stopping adapter cannot recreate state after a delete.
- Changing platforms resets platform-id state atomically (`ChannelStateStore.bind_platform`). A Channel remembers each main Agent's own conversation selections. Returning to a selection requires the same Agent identity, account context and live Session generation. Current access rules continue to apply (`channels/config-lifecycle.md`). A new state table must decide whether its rows name platform ids and belong in the `bind_platform` reset (`tests/core/channels/test_channels_platform_change.py`).
- Channel Session metadata (ChatSessionManager-owned Session store) has the Channel-owned keys `source_channel_id`, `platform`, `platform_conv_id`, and `last_reply_target {channel_id, platform_target, thread_id?, platform?}` (per-Session delivery state for completion relays and the messaging Tools' target fallback). WebUI Session browsing and retroactive linking (`session.link_channel`, which writes the same keys and appends no reply-surface note) depend on them: keep them stable when changing routing. Conversation pointers, conversation kinds and group participants are Channel state in `channels.db`, never Session metadata.
- `FileData` (`filename`, `media_type`, raw bytes) is the generic outbound file payload handed from tools/service code to adapters.

## Interfaces

- No Session or config persistence I/O runs on the Event Loop. Engine ingress takes one hop per database: conversation pointers and Run-button claims/restores on the `channels.db` pool (the `ConversationPointerStore`/`RunButtonBindingRegistry` seams of `ChannelStateStore`), route metadata, Session existence checks and notes on the Session database's pool (`ChatSessionManager.run_async`). Outbound work splits the same way. A closed database on either side fails with `DatabaseUnavailableError` before anything is sent, bound or created. Session write locks still protect note ordering against open Tool cycles.
- `ChannelService` is the domain facade: config reads and CRUD, lifecycle, health checks, `send(...)`, and async `ensure_outbound_session(...)`, which reads the conversation pointer on the `channels.db` pool and creates a missing Session with its metadata on the Session pool. Async config reads and writes touch `channel.json` only on the `channels.db` pool; sync reads (prompt/Tool checks, enabled-state checks, adapter construction) use `ChannelStorage`'s immutable published snapshot (`channels/config-lifecycle.md`). Runtime injects `credential_resolver`, so adapters never read `os.environ` themselves.
- Built-ins and Extensions share `ChannelService` platform registration. Factory contracts, configuration schemas, the live catalog and unload behavior: `channels/config-lifecycle.md`.
- The engine's ingress entry points are `handle_inbound_text`, `handle_inbound_media`, `trigger_internal_reply`, `trigger_interaction_reply` and `ensure_channel_session` (`channels/conversation-routing.md`). `should_respond(conversation, gating_texts)` is the public gating decision: direct always responds; groups respond in `"all"` mode, or in `"mention"` mode when mentioned/replying-to-bot or a wake-word regex matches (`channels/groups.md`).
- `ConversationTransport` is the typing.Protocol keeping the engine platform-free: display name, text send (reply/thread targeting, buttons where supported), activity indicator, media blocks, quoted messages, captions, message removal. Adapters classify the conversation (`direct`/`group`), supply display name, message id, addressing facts (`mentioned_bot`, `is_reply_to_bot`) and thread ids, and convert payloads into canonical content blocks; the engine owns every gating and routing *decision*.
- Every relayed Channel Run supplies `RunKind.CHANNEL` and a Chat-owned `ReplySurface` (platform, display name, Channel id, direct/group). Ingress adds the reply plan's target and thread as runtime-only fields so the matching messenger Tool follows the Run's own destination (`channels/reply-delivery.md`).
- Session-id derivation is a stable contract (WebUI browsing, `session.link_channel`): `group` -> `ch-<channel-id>-<chat-id>`; `direct` follows `dm_scope` - `per_conversation` (default) -> `ch-<channel-id>-<chat-id>`, `main` -> `ch-<channel-id>-main`, `per_peer` -> `ch-<channel-id>-u<user-id>`, `per_account_channel_peer` -> `ch-<channel-id>-<chat-id>-u<user-id>`. Ids with characters outside `[A-Za-z0-9-]` (email addresses) encode each such character as `_xx` per UTF-8 byte; long anchors use a digest (see `channels/conversation-routing.md`). The derived id does not show where the channel id ends, and Sessions are per Agent (routing and the anchor-collision rule: `channels/conversation-routing.md`).
- A failed adapter send raises `ChannelError` with `possibly_delivered` set unless nothing of the message can be visible, and marks it `retryable` only when the platform cannot have posted it. The messenger Tools and Run-button binding read it (`channels/reply-delivery.md`).
- `ChannelService.set_mail_sink(sink)` binds the `InboundMailSink` (`core/channels/mail.py`) that receives the mails no email conversation takes; Cron binds it (`channels/email.md`).
- `ChannelConfig.agent_id` and the Agent ids in `telegram_grants` are live references that the Identity Agent rename retargets through `retarget_agent_async` (`channels/config-lifecycle.md`).

## Interactive messages

Channels carry the neutral interaction contract of `core/extensions/interactions.py`; Extension-handled taps bypass the engine entirely (`extensions/capabilities.md`). Two prefixes are runtime-reserved: `run:<payload>` wakes the Agent through a durable one-shot origin binding, and `chk` checklist items toggle in the adapter without a Run (`channels/interactive-messages.md`).

## Conventions

- Channels are accessors. Do not put provider behavior, model fallback, or alternate chat-loop semantics in this domain.
- Where new channel code goes: platform-neutral conversation behavior (queueing, command handling, run trigger/relay, session routing/metadata) belongs in `engine.py`; platform I/O (library lifecycle, inbound parsing, media download, outbound send, activity indicator) belongs in the adapter module. New cross-platform features land in the engine once, not per adapter.
- Adapters share outbound text splitting and inbound attachment classification; never write a platform's own (`channels/adapter-io.md`).
- The engine serializes all work of one conversation through one FIFO; every queued candidate first reserves waiting-work capacity in `ChatRunManager` (at most 8 per chat, within the process-wide limit, `runs.md`), while immediate Commands consume none (`channels/conversation-routing.md`). Chat owns every Command workflow.
- Session history remains the single source of truth: Channels add routing metadata and contextual notes but keep no parallel transcript or separate mutable surface store. Only Assistant text from a completed Run or preserved partial text from an interrupted Run reaches the platform; Tool Results, Reasoning, and intermediate events stay in canonical Session history/SSE.
- Final assistant text for inbound platform turns is automatic. Explicit actions and files use `telegram` for Telegram, `channel_send` for other messengers (`tools/channel_send.md`), or Himalaya for email. Tool registration follows enabled Channel platforms (`runtime/hot-reload.md`). The System Prompt lists enabled Channels. Adapter liveness leaves both projections stable. A send through an unavailable Channel is an ordinary Tool failure.
- Channel logs (service, engine, adapters, and the `channel.identity.set` / `channel.admin.*` RPC lines) name only the Channel id, conversation kinds, and counts: external chat/user/thread/message ids, group scopes, platform display names, and derived Session ids stay out at every level; routine routing stays silent. Other owners log Session ids as usual; the log pipeline pseudonymizes a derived one (`logging.md`).

## Constraints & Gotchas

- Channel ids are bare slugs (`^[A-Za-z0-9][A-Za-z0-9_-]*$`), enforced at the `_normalize_channel_id` choke point every storage/service call funnels through - the id is a path segment and `delete_channel` rmtree's its directory, so a separator or `..` must never reach the filesystem layer. Tighten id handling here, never just at config validation. Reserved device names: `.vorch/PROJECT.md` -> Object IDs.
- A bound `agent_id` must match the full agent-id slug pattern - it flows into session paths on every inbound message; the file-load slug check is the defense-in-depth backstop for hand-edited configs.

## Agent-facing text

This domain owns interaction Run notes (`_format_interaction_note` in `_conversation_content.py`) and group Tool-access refusals (`_conversation_access.py`). Before you change, add or delete a sentence of them, read `channels/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Changing Channel CRUD, config reads, Telegram setup, platform registration/factories, token or Agent changes, the Identity Agent rename retarget, adapter supervision or health logging -> `channels/config-lifecycle.md`
- Changing Session routing, conversation pointers, the per-conversation FIFO or capacity, ingress entry points, Commands and `/new` navigation, or chat-id migration -> `channels/conversation-routing.md`
- Changing group response gating, group roles and access, the group Tool ceiling, or observed or quoted context -> `channels/groups.md`
- Changing how Run answers and other replies reach the platform: Run relay, owed replies and restart recovery, reply threading, send retries or `possibly_delivered` -> `channels/reply-delivery.md`
- Changing buttons, Run-button bindings, taps or checklists -> `channels/interactive-messages.md`
- Changing Slack Socket Mode, Mattermost, WhatsApp pairing/bridge, their shared transport I/O, or the socket receipt window -> `channels/network-platforms.md`
- Changing the Discord Gateway adapter (message-content intent, history backfill, thread routing, attachments, typing, replies, send limits) -> `channels/discord.md`
- Changing the Telegram adapter (setup links, polling and its inbox, update parsing, media ingestion, typing indicator, button-tap completion, Telegram send behavior) -> `channels/telegram.md`
- Writing or changing an adapter's outbound text splitting or inbound attachment classification -> `channels/adapter-io.md`
- Changing the email adapter: IMAP watermarks, mail routing and sender authentication, the inbound mail sink, SMTP sends and threading -> `channels/email.md`
- Choosing how to surface information to the Model (notes vs reminders vs quoted context) -> `model-communication.md`
