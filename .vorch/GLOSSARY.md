# Glossary

vBot terms shared across domains. The linked maps own their contracts.

## Agent
The participant vBot runs in a Session, providing identity, instructions, Model, Tools and Skills (`agent.md`). Not the coding agent working on this repository or a background process.

- An Identity Agent has stored configuration, a Workspace and personal Memory.
- A Project Agent is a Team member resolved from the repository without a Workspace or personal Memory (`projects/resolution.md`, Config Agent in code).
- A Built-in Agent is an Identity Agent vBot maintains and hides, such as the Librarian (`agent.md` -> Built-in Agents).
- A Temporary Agent is managed by an Extension (`agent/temporary-agents.md`).

## Placement
An Identity Agent's role as a Chat Agent for ordinary conversation selection, a Helper for individually granted delegation or a Private Agent tied to a Chat Agent (`agent/placement.md`).

## Agentic Loop
The Chat cycle in which the Model receives input, calls Tools and receives their results until it answers without Tool calls (`chat.md`). Not an event loop.

## Provider
An external service or local model harness that offers Models to vBot (`providers.md`). Not the Model that processes a request.

## Connection
An authentication and wire variant of one Provider with its own endpoints and catalog behavior (`providers/connections.md`). Not a network connection.

## Account
A credential slot on one Connection (`providers/connections.md` -> Identity and Accounts). Not a user identity or a separate Model catalog.

## Model
An endpoint at one Provider with its own id, capabilities and context window (`models.md`). The same underlying Model has a separate entry per Provider.

## Reasoning
A Model's capacity for internal reasoning before answering, which thinking effort can steer (`models.md`, `providers.md`). Distinct from Chain of Thought (CoT), the reasoning output.

## Decision Model
A native endpoint that evaluates evidence against typed questions and returns probabilities, choices or scores (`model_tasks/decisions.md`). Not a Chat Model prompted for JSON.

## Data snapshot
A verified copy of all canonical databases registered in the data-store marker and the JSON document set (`database/snapshots-and-recovery.md`).

## Configuration backup
A deduplicated copy of the JSON document set and other configuration files, restorable per file. It contains no databases (`database/config-backups.md`).

## Archive Entry
The unit vBot archives on deletion of an Identity Agent, Project or Session, including its Sessions and files. Some entries can only be purged (`archive.md` -> Data Model). Deleted Skills have a separate Skill Archive (`skills.md`).

## Session
A persisted conversation with its Message history, owned by one Agent at a time (`sessions.md`). Distinct from a Run, a Workspace, a login session or the coding agent's session.

## Session generation
One incarnation of a Session address (`sessions.md` -> Storage Contract). Reusing the address after archiving creates a new generation. Not a history revision or format generation.

## Current view
The history a Session shows and uses for Model context, combining its own active entries with the history visible at its fork point (`sessions/lineage.md` -> Views).

## Own audit
The Session's own entries from its fork point, including superseded ones and excluding inherited or materialized prefixes (`sessions/lineage.md` -> Views).

## Ephemeral Session
A user-requested throwaway Session that never becomes current, enters ordinary lists, feeds Recall or contributes to learning (`sessions/lists-and-metadata.md` -> Ephemeral Sessions). Not an Extension's temporary Session or a Scratch Area.

## Sub-Agent
A Session another Session (the Parent Session) started with the `subagent` Tool to report back, together with the Agent working in it (`subagents.md`). Not the coding agent's own subagents.

## Agent tree
A root Session and all its descendant Sub-Agents (`subagents/tree-control.md`). The links connect Sessions, not Agent identities.

## Memory
Curated durable facts and preferences owned by an Identity Agent or shared by a Project (`memory.md`). Recall of earlier conversations uses Session history.

## Run
One execution with a durable identity in a Session, from the initiating request through any Steers and Model and Tool steps to a terminal outcome (`runs.md`). Not a single Provider request.

## Run Admission Guard
A temporary block on new Runs in a Session, Agent or Project scope during a change such as archiving (`runs/queue-and-admission.md` -> Guard scopes). Not a cancellation or storage lock.

## Silent answer
An Assistant answer of exactly `[SILENT]`, retained for the Model without delivery, marking or forwarding (`runs/events.md` -> Silent answer). Distinct from an empty answer.

## Queue
A Session's ordered waiting messages and Run requests (`runs.md`). Not a background job system or Provider queue.

## Automation
A configuration that starts an Agent on one trigger with a Session rule, prompt and result destination (`automation.md`). Distinct from Session Goals and Reflection reviews.

## Session Goal
An objective the user sets for one Session, pursued through automatic Runs (`automation/goals.md`).

## Steer
Delivery of a queued User message into the Session's active Run for its next Model request (`runs/queue-and-admission.md` -> Steering). Distinct from starting a new Run or cancelling one.

## Session activity
The server's assessment of unfinished work in a Session, including waits for automatic follow-up (`activity.md`). Distinct from Agent attention, background job listings and Sub-Agent activity files.

## Work span
The user-facing duration of one piece of Session work across Runs and intervening waits (`activity.md`). Distinct from a Run's duration.

## Pending wake
Work or a held result expected to start a Run without user input (`activity.md`). Excludes Queue items.

## Agent Takeover
Moving an existing Session with its id and history to another Agent via `/agent` (`chat/commands.md`). Handoff (`/handoff`) starts a fresh Session with a summary.

## Accessor
A client interface to vBot through the server, such as WebUI, Desktop, Android, CLI or Channels (`server.md`). Not a Provider Adapter.

## Access Mode
The host's choice of server admission and sign-in policy (`access.md`). Distinct from an Agent's Tool access and the server's startup mode.

## Local access token
A per-start bearer token for host access over direct loopback (`access/accessor-contracts.md`). Distinct from a Device token or the private shutdown credential.

## Login ticket
A short-lived, single-use secret that lets a signed-in client sign a browser in to the WebUI (`access/accessor-contracts.md`).

## Desktop Client
The Windows installation for connecting Desktop to a remote server, without a local server (`cli/application.md`). Distinct from a running Desktop window.

## Device
A client installation approved to sign in to an authenticated server with a revocable token (`access.md`). A computer can hold several Devices. Distinct from a presence Client.

## Computer
A server, Desktop or SSH host for Session execution, or an Android phone sharing specific capabilities with an Agent (`computers.md`). A phone cannot be a Session execution host.

## Skill
A reusable Agent playbook in a `SKILL.md` with optional support files (`skills.md`). Distinct from a Tool that performs an operation or a Skill of the coding agent's harness.

## Background Writer
Reflection or the Librarian acting under narrower Skill write permissions than an attended Agent (`skills/history.md` -> Write rules).

## System Reminder
Kernel-authored context the Model receives in a user message wrapped in `<system-reminder>` tags without a visible user turn (`model-communication.md`). It can come from a Session note or exist only in the request. Not a System Prompt or a user notification.

## Prompt epoch
The stretch of a Session during which the System Prompt and Tool list stay pinned for Provider cache reuse (`chat/request-building.md`). It starts with the Session or after successful Compaction or soft compaction and can span many Runs.

## Soft compaction
Starting a new prompt epoch with cleaned Context when the Provider prompt cache is cold, without a summary, Model call, checkpoint or change to canonical history (`compaction/soft-compaction.md`).

## Tool
A named function vBot offers an Agent during a Run, with a description, JSON Schema and access policy (`tools.md`). Not a tool of the coding agent's harness.

## On-demand Tool
An allowed, callable Tool whose full definition stays out of the Model's Tool list until loaded (`tools/load_tools.md`). Distinct from a deferred Tool.

## Session Grant
In Tool selection, a capability Chat derives for one Session (`tools/access-policy.md`). In Permission Rules, extra access the user grants that Session when approving a Tool call (`permissions/approvals.md` -> Session Grants).

## Service
A named product-integration query or action of vBot or an Extension (`extensions/host.md`). Not a Managed Service, Provider or Home Assistant service.

## Permission Rules
Rules governing the paths, commands and hosts an Agent's Tools can access (`permissions.md`). Distinct from Tool selection or server Access Mode.

## Permission Profile
A named set of Permission Rules shared by the Agents that select it (`permissions.md`). Editing a custom profile affects every Agent using it.

## Permission Boundary
The effective access limits for one Run, including inherited restrictions and protected locations (`permissions.md`).

## Permission Ceiling
A resolved set of restrictions inherited from whoever caused a Run (`permissions/wiring.md`). Not a Project's Tool or Skill selection.

## Agent Secret
A value the user lets an Agent use by reference without seeing it (`secrets.md`). Distinct from credentials vBot uses itself and Agents cannot reference.

## Secret Store
A data directory's encrypted document holding vBot credentials, OAuth tokens, ingress secrets and Agent Secrets (`secrets.md`). Not the OS keychain.

## Workspace
An Identity Agent's home for identity and Memory files and its working directory unless a Project or SSH working directory is selected (`agent.md`). Not a Project repository or the coding agent's workspace.

## Project
A registered repository with Sources, Team, defaults, Skills and Team overrides (`projects.md`). Its runtime state lives in vBot's data directory.

## Project Anchor
A Project's vBot-owned data directory with its configuration and durable identity (`projects/configuration.md` -> Anchor Layout). Distinct from the repository.

## Working Project
The Project supplying a Session's working directory, Skills and Project Context for its lifetime (`sessions/ownership.md`). An Identity Agent's Session can work in a Project while its addressing Project remains empty.

## SSH working directory
An operator-selected remote host and directory for a Session's file and process Tools, chosen directly or through its Working Project (`computers/ssh.md`).

## Project Context
The instructions, path, Skills and enabled Project Memory supplied for the Working Project or loaded explicitly by an Identity Agent through the `project` Tool (`projects.md`). Loading it changes neither Team membership nor working directory.

## Scratch Area
Temporary space in vBot's data directory for one conversation and its Agent tree with a separate Scratch folder per Session (`tools/scratch.md`). Not a Workspace, user delivery location or the coding agent's scratchpad.

## Team
A Project's addressable Agents from its active Sources (`projects.md`). Membership belongs to the Project, independently of vBot's stored Agents.

## Default Project
The Working Project for an Identity Agent's new Sessions unless their creator selects another Project, the Workspace or an SSH working directory. Also called Rooting (`agent.md`).
