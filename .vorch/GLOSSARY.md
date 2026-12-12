# Glossary

vBot's shared terms, distinguished from the coding agent's environment and other systems. How a concept works lives in its domain map.

## Agent
A Session participant that vBot runs: it supplies the identity, instructions and runtime configuration (Model, Tools, Skills) for a Session's Runs (`agent.md`). Not the coding agent working on this repository, a background process, or a Session. Kinds:
- Identity Agent: stored with its own configuration, Workspace and Memory; placed as a Chat, Helper or Private Agent (`agent.md` -> Terms).
- Project Agent: a Team member resolved at runtime from its Project's repository, without Workspace or personal Memory; code calls it Config Agent (`projects/resolution.md`).
- Built-in Agent: an Identity Agent vBot keeps itself and hides, such as the Librarian, which keeps other Agents' Skills small (`agent.md` -> Built-in Agents).
- Temporary Agent: managed by an Extension (`agent/temporary-agents.md`).

## Agentic Loop
The chat processing cycle: the Model receives a user message, produces text and/or Tool calls, and receives Tool results until it answers without Tool calls (`chat.md`). Not an event loop, game loop or separate process.

## Provider
An external service or locally installed model harness that supplies Models and routes requests to them, connected through vBot's Provider configuration (`providers.md`). Not the Model that processes the requests.

## Model
An AI endpoint at one Provider, with its own id, capabilities and context window; the same underlying Model has a separate entry per Provider (`models.md`). Not the Provider that hosts it.

## Reasoning
A Model's capability to reason internally before its final answer, which an Agent's thinking effort steers where the Model supports it (`models.md`, `providers.md`). Not Chain of Thought (CoT), the reasoning output itself.

## Decision Model
A native Model endpoint that evaluates supplied evidence against typed questions and returns probabilities, choices or scores instead of generated text (`model_tasks/decisions.md`). Not a Chat Model prompted to produce JSON.

## Archive Entry
The restorable unit a delete creates: deleting an Identity Agent, Project or Session archives it with its Sessions and files instead of erasing it, and the entry is later restored or purged as a whole (`archive.md`). Not a hidden live resource, a compressed file, or a deleted Skill, which moves into its Skill home's own archive (`skills.md` -> Skill Archive).

## Session
A persisted conversation belonging to exactly one Agent, holding its Message history (`sessions.md`). Distinct from its Agent, Workspace files and an active execution (Run). Not the coding agent's own session or a login session.

## Session generation
One incarnation of a Session address: archiving ends it, and recreating the address starts a new generation that inherits no derived state (`sessions.md` -> Storage Contract). Not the Session id, its history revision, or the Generation 1 format.

## Ephemeral Session
A throwaway Session the user asked for when starting it: never the Agent's current Session, never listed, recalled or learned from, and deleted some time after its last activity (`sessions/lists-and-metadata.md` -> Ephemeral Sessions). Not a temporary Session of an Extension-managed Agent, and not a Scratch Area.

## Sub-Agent
A Session that another Session started through the `subagent` Tool to work on a task and report back, together with the Agent working in it; the starting Session is its Parent Session (`subagents.md`). Not the coding agent's own subagents.

## Memory
Curated durable facts and preferences about the user and the work, owned by an Identity Agent or shared by a Project and available through the Agent's prompt or the `memory` Tool (`memory.md`). Not scratch notes, Session history, or a search index; recalling earlier conversations uses Sessions.

## Run
One Session execution with a durable identity and lifecycle: an initiating request, any User messages steered into it, and all Model output and Tool calls until it completes, fails, is interrupted or is cancelled (`runs.md`). Can span multiple Model/Tool steps; not an Agent, Session, or single Provider HTTP request.

## Silent answer
An Assistant answer that is exactly `[SILENT]`: it stays in the Session for the Model but is shown, sent, marked or forwarded to no one (`runs/events.md` -> Silent answer). Not an empty answer, which Chat retries as an incomplete response.

## Queue
A Session's ordered waiting work: messages and other Run requests that arrive while the Session is busy wait there and start as Runs one after another (`runs.md`). Not a background job system or a Provider's request queue.

## Automation
A configuration that starts an Agent on one trigger, with a Session rule, a prompt supplied by the user or calling program, and a result destination (`automation.md`). Python code calls it a Cron job. Session Goals and Reflection reviews have their own lifecycles.

## Steer
Delivering a queued User message into the Session's active Run, where the Model sees it at its next request, instead of waiting for a Run of its own (`runs/queue-and-admission.md` -> Steering). Not a new Run, and not a Cancel.

## Session activity
Whether a Session's work is finished, as the server reports it to every Accessor; a Session that still waits for work that wakes it by itself, such as Sub-Agent answers, is not finished (`activity.md`). Not Agent activity (a Run's share in an Agent's attention status), the background job list, or a Sub-Agent's activity file.

## Agent Takeover
Moving the current Session, with its id and full history, to another Agent with the `/agent` command; the target owns it from then on (`chat/commands.md`). Not Handoff (`/handoff`), which writes a summary into a fresh Session.

## Accessor
A client-facing interface to vBot (WebUI, Desktop, Android, CLI including its TUI, or Channels), communicating with the server (`server.md`), not directly with Providers. Not a Provider or Provider Adapter.

## Access Mode
Which clients a vBot server admits and whether they must sign in: `local`, `lan` or `authenticated`, chosen by the host for each server start (`access.md`). Not an Agent's Tool access, a Project's Skill selection, or the server's startup mode.

## Device
A client installation (browser profile, Desktop, Android or CLI) approved to sign in in Access Mode `authenticated`, with a revocable token (`access.md`). Not an Accessor kind, a Client in the server's presence registry, a Channel, or the computer itself: one computer can hold several Devices.

## Computer
A host that executes Session work (the server, Desktop or an SSH host) or an Android phone sharing specific capabilities with an Agent (`computers.md`). A phone cannot be selected as the execution host for a Session.

## Skill
A reusable Agent playbook: a `SKILL.md` that teaches a task, domain workflow or convention, optionally with helper files in its directory, which an Agent loads when it needs it (`skills.md`). Not a Tool, which performs an operation, and not a skill of the coding agent's own harness.

## System Reminder
A note vBot adds to a Session to inform the Model without a visible user message; the Model receives it as a user message in `<system-reminder>` tags (`model-communication.md`). Not a System Prompt, a real user turn, a server or UI notification, or the coding agent's own system reminders.

## Prompt epoch
The stretch of a Session from its start, a successful Compaction or a soft compaction to the next one, during which the System Prompt and the Tool list stay fixed so the Provider prompt cache holds (`chat/request-building.md`). Not a Run, which is one turn inside an epoch.

## Soft compaction
Starting a new prompt epoch with a cleaned effective Context, without summary or Model call, when the Provider prompt cache is cold anyway (`compaction/soft-compaction.md`). Not a Compaction: it writes no checkpoint and leaves canonical history unchanged.

## Tool
A named function vBot offers an Agent during a Run, with a description, JSON Schema and Tool access policy (`tools.md`). Not a tool of the coding agent's own harness.

## Service
A named product-integration query or action of vBot or an Extension (`extensions/host.md`). Not a Managed Service, Provider, or Home Assistant service.

## Permission Rules
Rules governing the paths, commands and hosts an Agent's Tools can access (`permissions.md`). Not Tool selection or the server's Access Mode.

## Permission Profile
A named set of Permission Rules shared by the Agents that select it. Editing a custom profile changes the rules for every such Agent (`permissions.md`).

## Agent Secret
A value such as a password, API key or login that the user gives an Agent to use by reference without the Agent seeing it; vBot inserts the value only where a Tool accepts it (`secrets.md`). Not the Secret Store's credentials or OAuth tokens, such as Provider keys, which vBot itself uses and no Agent can reference.

## Secret Store
The encrypted document of a data directory, with its data key, holding vBot's credentials, OAuth tokens, ingress secrets and Agent Secrets (`secrets.md`). Not the OS keychain.

## Workspace
An Identity Agent's home for identity and Memory files, and its working directory unless a Project or SSH working directory is selected (`agent.md`). Not a Project's repository or the coding agent's workspace.

## Project
A registered repository with Sources, Team, defaults, Skills and Team overrides; its runtime state lives in vBot's data directory (`projects.md`). Not the repository directory itself, an Agent, or a Workspace.

## Project Anchor
A Project's vBot-owned directory in the data directory, holding its `project.json` and durable identity (`projects/configuration.md` -> Anchor Layout). Not the repository at the Project's `cwd`.

## Working Project
The Project a Session works in for its whole life: its file and shell work, Project Skills and Project Context come from that repository (`sessions/ownership.md`). Not the Default Project, which only seeds new Sessions, and not the Session's addressing Project, which stays empty for an Identity Agent's Session working in a Project.

## SSH working directory
An operator-selected host and directory where a Session's file and process Tools work, selected directly or through its Working Project (`computers/ssh.md`).

## Project Context
The instructions, Project path, Project Skills and enabled Project Memory that tell an Agent how to work in a registered Project, supplied for its Working Project or loaded explicitly by an Identity Agent through the `project` Tool (`projects.md`). Not Team membership, a Working Project, or a change of the working directory.

## Scratch Area
The temporary area in vBot's data directory for one conversation and its Sub-Agent tree, with an own Scratch folder for each participating Session (`tools/scratch.md`). Not a Workspace, Memory, a delivery location for the user, or the coding agent's own scratchpad directory.

## Team
A Project's addressable Agents, combined from the Project's active Sources (`projects.md`). Membership belongs to the Project, not to vBot's stored Agents; loading Project Context does not make an Identity Agent a member.

## Default Project
The Working Project for an Identity Agent's new Sessions unless their creator selects another Project, the Workspace or an SSH working directory. Also called Rooting (`agent.md`).
