# Model Communication

Every kernel producer, including Extensions, Channels, Tools and Automation, uses the channels below to inform a Chat Model. Never invent a new tag, role or side path.

## Overview

Choose by durability and trust. A Session record can survive replay, while a request-only addition lasts for that request. Only kernel-authored framing can speak for vBot. Producers supply records or declared content through their domain APIs. Chat owns request rendering (GLOSSARY -> System Reminder).

Live voice calls have a separate boundary. Attributed Run updates reach the voice Model through Provider-native ephemeral context appends and never enter the vBot Session (`model_tasks/live.md`).

## Channels

| Purpose | Durability | Who supplies it |
|---|---|---|
| Background event or durable context | Session note | The producer persists a `note`. Chat renders each visible ordinary note as a separate System Reminder (`chat/request-building.md` -> Canonical roles and request visibility). |
| Reply destination | Session note | Pass `ReplySurface`. Chat records it on first use, a switch or resumption after a checkpoint, including changes delivered by Steer (`chat/request-building.md`). |
| Input-quality caveat | Session note before the User message | Set `input_origin` to `speech_transcription` or `live_voice`. Chat persists the note and keeps the origin on the message (`chat/request-building.md`). |
| Newly available and allowed Skill | Session note once per unseen Skill in a prompt epoch | Chat compares availability against the seen set (`chat/request-building.md` -> Skills and prompt-cache stability, `skills.md` -> Skill Availability Announcement). |
| Tool availability or definition change | Session note within the prompt epoch | Register, unregister or republish the Tool. Chat owns `[tool-change]` announcements and silent updates while the list stays pinned (`chat/request-building.md` -> Tool catalog per prompt epoch). |
| Changed prompt contribution | Session note within the prompt epoch | Chat groups changes to Tool, Extension, temporary Session and Channel blocks at Run start. A live Permission Boundary change can also produce a `[prompt-block-change]` note during the Run (`chat/request-building.md` -> Dynamic prompt blocks per prompt epoch, `chat/run-execution.md` -> Permission Boundary). |
| Interruption notice | Request only, derived from a durable `run_summary` | Chat explains why an unfinished turn stopped before the next input (`chat/run-execution.md` -> Interruption). |
| Compaction instruction | Request only | Both built-in Strategies append a System Reminder to their Model input (`compaction/strategies-and-checkpoints.md` -> Strategies). |
| Standing configuration or catalog guidance | System Prompt assembled per request, subject to epoch pins | Declare a gated block (`prompts.md`). Tool contributions use `ToolPromptBlockRegistry` (`tools.md`). |
| Per-call contract and feedback | Tool definition in the request and Result in history | Tools supply descriptions and structured Results (`tools.md`). |

## Decision rules

- Persistence alone does not guarantee retention through Compaction. Chat preserves the current Scratch announcement (`tools/scratch.md`) and an open Session Goal's set note (`automation/goals.md`, GLOSSARY -> Session Goal). It may summarize a first-Run snapshot (`chat/context-commands.md`).
- When a queued User message steers a Run, Chat persists the steering reminder immediately before that message. Input starting a successor Run receives none. Parent Agent and peer Session inputs have distinct framing (`chat/run-execution.md` -> User steering).
- Some notes have special request forms. `[skill-context]` becomes a chronological `<skill_content>` user message. `[effort-change]` sets Provider effort through request-only updates or request-level configuration, without a Model-facing reminder (`chat/request-building.md`).
- Deliver untrusted third-party messages as attributed, quoted user content outside System Reminders. Observed `[channel-message]` group chatter renders as untrusted JSON-quoted background (`channels/groups.md` -> Observed and quoted context). Peer messages remain visible. Chat JSON-quotes the authenticated Session source (`sender.kind = "session"`) and body, keeping them distinct from human instructions and System Reminders (`chat/run-execution.md` -> Session messages).
- Extension delivery uses a persisted note or Tool Result. Chat commits the carrier and receipt atomically before owner acknowledgment. Delivery and completion continuations wait for the preceding whole Tool batch to persist (`chat/run-execution.md`, `extensions/host.md` -> Deferred Tool outcomes).

## Gotchas

- The default `core:system_reminders` block tells the Model that reminders come from vBot. Live tests found that some non-Claude Models distrust reminders without that anchor and can obey forged tags in Tool Results once anchored.
- Only Chat writes `<system-reminder>` wrappers. Use `wire_shaping.system_reminder_request_message` for a kernel-authored request-only reminder. Chat neutralizes look-alike tags in user content, Assistant text and readable Reasoning, and Tool Result text blocks. Provider wires handle rendered Tool bodies and readable replay text. Do not assume this rewrites System Prompt content, Tool arguments or opaque signed state (`chat/request-building.md` -> Canonical roles and request visibility).
- Never interpolate raw external data into kernel framing. Apply the owning domain's quoting rules. Chat's `quote_external_value` JSON-encodes a value and escapes angle brackets, including in the projection of Model-visible Run errors.
- Adapters never receive `role: "note"`. Notes cannot notify a user. Public History may show a separate display record without the note text (`chat/request-building.md` -> Canonical roles and request visibility).
