# Software Factory

The bundled `resources/extensions/factory/` Extension owns the team, Leader Chat, assignments, decisions, Board and Jobs of each Project Factory. It uses the host's canonical Sessions, Runs and Queue. Neither the host nor Swarm participates in Factory membership, discussions or work planning.

User decisions 2026-11-25: each registered Project can have one Factory with a permanent Leader and optional Specialist Agents. Repeatable work is modeled as minimal Jobs (required `name` and `prompt`; optional `description`, `agent_member_id` with Leader fallback, `enabled`, and `schedule`/`webhook` triggers) rather than Workflow graphs, Cards, or Kanban tasks. Job Runs execute in canonical Sessions, complete normally as `done` or report status via `factory_job_status`, surface "near the loop" attention, and resume via direct Session replies.

## Terms

Shared Agent, Session, Run, Tool and Project vocabulary lives in GLOSSARY.

### Factory
A permanent working environment for a registered Project, with a Leader, Specialist members, Leader Chat, and Jobs. Not the repository-scanned Project Team defined in GLOSSARY.

### Factory Team
The persistent Identity Agent memberships of one Factory (its Leader and Specialists). Not the scanned Project Team defined in GLOSSARY, and not temporary Sub-Agents.

### Leader
The permanent primary member of a Factory who chats with the user in the Project overview and manages Jobs via `factory_jobs`.

### Specialist
A permanent Factory member (linked or Factory-created Identity Agent) with a role, standing instructions, and optional Model or access boundaries.

### Assignment
One brief pursued through a dedicated Leader Session, with a durable identity across Session replacements. A Job can contribute to one or lead to one.

### Participant
One Leader or Specialist role in an assignment. The same permanent Specialist can participate several times with different Models.

### Decision
A question or choice bound to a specific brief and result revision. Required decisions prevent completion. Optional feedback need not interrupt work.

### Job
A reusable named prompt with optional description, assigned member (defaults to the Leader), enabled flag, and schedule or webhook triggers.

### Job Run
One canonical Session execution of a Job (`queued`, `running`, `needs_attention`, `done`, `failed`, `cancelled`) with an origin (`manual`, `leader`, `schedule`, `webhook`, `public_tool`).

### Trigger
A Job's `schedule` or `webhook` that queues Job Runs automatically; Cron owns schedule and webhook mechanics (`automation/cron.md`, `extensions/host.md`).

## Ownership

- `_registration.py` declares page `board` ("Software Factory"), the global `wip_limit` setting, public `factory` Tool, private Session Tools (`factory_job_status`, `factory_jobs`, `factory_settings`, `factory_members`, `factory_assignments`, `factory_board`), Session runtime callbacks, and management operations (with `job.secret` as a secret operation); import and registration acquire no resources.
- `extension.py` coordinates native and Job admission under a shared state lock. Host Run starts execute outside that lock and fence callbacks only for the starting group. It owns scheduling, Project resolution, host lifetime, `_runtime_owner` dispatch (`fjob.*` -> `job_execution`, `native.*` -> `native.sessions`), and the `board` attention badge.
- `_management.py` dispatches `catalog`, `job.*`/`job_run.*`/`dashboard.get` (`_job_management.py`), and `agent.*`/`factory.*`/`member.*`/`conversation.*` (`_native_management.py`). Job, assignment and native management operations share the schema builder in `_native_values.py`.
- `store.py`, `_jobs_schema.py`, `_jobs_store.py`, and `_native_store.py`: `host.open_database("factory", ...)` opens `ext.factory.factory`. `_jobs_schema.py` adds Generation 1 tables (`factory_jobs`, `factory_job_runs`, `factory_job_trigger_receipts`) alongside `native_*` tables (`_native_schema.py`). Legacy Workflow, Card, setup, and Library tables remain on disk and inert; declared `MIGRATIONS` stay intact so existing databases open cleanly.
- `_native_records.py` provides shared JSON encoding and error construction for Factory persistence. It imports `FactoryError` lazily because `store.py` composes the stores that use it.
- `_job_triggers.py` reconciles Job triggers to host triggers keyed `job:<factory_id>:<job_id>:<trigger_id>`, condenses webhook payloads (GitHub-aware, up to 20 commits, 4000-char field limit, up to 20 runs per fire), and deduplicates ordered Cron fires in the same transaction as the Job Run. The newest schedule occurrence or webhook sequence fences replay. Each live trigger retains one schedule receipt or the latest 20 webhook receipts, which older releases can also read. Opaque legacy receipts retain exact-match deduplication.
- `_job_execution.py` admits queued Job Runs within `wip_limit`, creates/reuses canonical Session group `fjob.*` with `identity_agent` and `identity_incarnation`, settles normal completion to `done`, handles `reply_run` and `cancel_run`, reconciles interrupted `running` runs on startup, and publishes `job_runs` changes and attention notifications.
- `_job_tools.py` handles private Session Tools `factory_job_status` (`fjob.*` runs) and `factory_jobs` (Leader-authenticated via `native.*` execution). `_public_tool.py` handles the public cross-Factory `factory` CRUD Tool. Both Tools delegate Job mutations, member lookup, trigger reconciliation and publication to `_job_management.py`.
- `_native_management.py`, `_native_identities.py`, `_native_execution.py`, `_native_sessions.py`, `_native_discussions.py`, and `_conversations.py` own Factory and Specialist CRUD, durable identity reservations/incarnation proofs, and Leader Chat (`native.*` group, topic-backed Session).
- `_job_agent_text.py` and `_native_agent_text.py` own Agent-facing Tool definitions, run instructions, Leader job catalog context, and bounded data wrappers.
- `ui/` (`FactoryPage.svelte`, `pageModel.svelte.js`, `OverviewTab.svelte`, `JobsTab.svelte`, `TeamTab.svelte`, `SettingsTab.svelte`, `JobRunDetail.svelte`, `TriggerEditor.svelte`, `RecordEditor.svelte`, `FactoryChat.svelte`) owns page state and presentation through the generic Extension bridge; assets build to `web/`.

## Factories, Team, and Leader Chat

- Each registered Project has at most one Factory in `native_factories` (`project_id` UNIQUE), with a `leader_member_id`, `remit`, `state` (`active` or `paused` or `archived`), and `config` boundaries (`allowed_models`, `allowed_skills`, `allowed_tools`, `denied_tools`, `permission_ceiling_profile`, `permission_ceiling`).
- Factory creation (`factory.create`) reuses an existing personal Agent (`leader_agent_id`) or creates a new Leader (`leader_name`, `leader_model`). Specialist creation (`member.create`) allocates a durable Factory-owned Identity Agent via `native_identity_reservations`; `member.add` links an existing personal Agent without altering its global profile.
- When the Factory creates a Leader or Specialist, it omits Tool access and Skills from `host.identity_agents.create` (`_native_identities.py`). The Agent store saves both selections from the creation template as the Identity Agent's own values (`agent/configuration.md`). A member's own `allowed_tools`, `allowed_skills` and `denied_tools` stay optional Factory-local narrowing, intersected at Session build with the Identity Agent's selection and the Factory boundary; a linked personal Agent keeps its own configuration (`test_factory_public_tool.py` fake `create_identity`).
- Retiring a Specialist atomically clears its Job assignments. Existing Job Runs retain their recorded member. A named migration clears assignments left by earlier releases.
- Archiving stops open assignments and retires pending reviews and conversation inputs in the same transaction. The Extension also cancels pending Job Runs and disables triggers. Restoring keeps the same Factory, Jobs and team and returns it to the paused state. Reactivation cannot replay the retired work.
- Native and Job Sessions use `identity_agent` and `identity_incarnation` (`agent_proof`) owned-execution mode so the host attaches the Project's Working Project while preserving the Agent's Workspace, personal Memory, private Skills, and SOUL.
- Project intake and assignment Leader Sessions opt into operator Chat through the owned Session runtime. The host owns the composer, submissions, Queue, Steer, cancellation and Permission requests. Specialist and Job Sessions are inspectable. Job replies use the explicit Job operation. A new intake leaves existing assignments and previous conversations intact.
- `_conversations.py` resolves draft keys and prepares Sessions. Leader Chat uses `_native_topics.py` for topic persistence and conversation history, including results linked to legacy tasks. Old topic posts are drained in whole chronological batches before switching to native Chat. Programmatic `conversation.send` has a distinct durable Extension receipt and never conveys human authority. The Leader gets the Job catalog initially and on change at a Model request, including an empty catalog after deletion.
- `_native_binding.py` narrows private Tools for each Session at creation. Grant checks are separate from membership and current owner checks on use. Configuration changes fence old Sessions. `_native_sessions.py` owns admission, receipts, pause/drain and continuation. A permanent stop withdraws held human inputs.
- `factory_settings` and `factory_members` are private Session Tools scoped to the active Factory execution. Settings can rename that Factory. A supplied id must match; an explicit revision on a membership or Factory change is checked before mutation. Model, Reasoning and capacity fields sent in earlier membership dialects are refused with the operator-owned alternative. Member creation allocates an Agent; `add` links an existing Agent.

## Assignments, decisions and discussion

Python receives full outcome text on assignment and Job Run list pages, including questions and reasons. A Leader's `factory_jobs result` returns the complete worker answer from the requested offset in Python. Board pages include complete visible quotes and entries without a text budget. Scope checks, field selection and record pagination apply in both modes.

- `_assignments.py`, `_assignment_management.py` and `_assignment_tools.py` own assignment state, immutable source references, brief revisions, participants and the private Leader Tool. Project Chat can promote a request. First human admission pins the source Run and generation of a draft. An incomplete source is explicitly identified. Participant Model and thinking overrides are local to the assignment. Record the observed Model from the actual request.
- `_assignment_decisions.py` publishes result revisions with options, evidence and gaps. Operator responses check the exact viewed revision and deduplicate by request id and content. Changing a result invalidates old choices. Feedback can refer back to the version the operator saw. Completion needs a current result, addressed responses and no required decisions or pending work. Repository handoffs carry both refs and full commit IDs. No guarded integration is installed, so review remains manual.
- `_board.py`, `_board_read.py`, `_board_schema.py` and `_board_events.py` own the private assignment Board. Each independent candidate starts with only `factory_board`, without Skills or personal and Project Memory. This restricts information flow, it is not filesystem isolation. Private submissions remain separate until the Leader reveals selected revisions together. A round ends on responses or cutoff (one hour by default). Missing, declined and duplicate actual Models remain visible. Check membership again on reads, replies and delivery. A Board carries text, not the contents of source Attachments.
- `_returns.py` records work atomically with its cause. Pin each standalone review to intake before waiting for capacity. Freeze exact batches with a Session receipt, acknowledge only those items and move provenance with the continuing root. A lost delivery of an operator response remains identifiable on resume. `_followup.py` settles each turn once, returns Specialist outcomes and wakes idle assignments up to twice per progress revision, then shows a blocker. An explicit cancellation requires a new message or resume. Paused and stopped work cannot start itself.
- Scheduling rotates native work, returns, Jobs and human input. Counts include admission and drain. Serialize potential writers within a Factory, including Leaders and Jobs, even with unlimited WIP. Independent proposals may run concurrently. Project-specific checkout management and repository policy stay with the Project.
- `_management.py` exposes `assignment.submit` and `assignment.outcome` to registered Extensions. The host supplies the caller name. The caller, Factory and digest of the private request id scope submission retries and bounded outcome reads. `assignments` is the invalidation Resource. No Service accepts choices, Board reads or Chat input. Operator-only page actions and projections require a verified operator including the manual CLI.

## Jobs, Triggers, and Job Runs

- Jobs (`factory_jobs`) require `name` (1-200 chars) and `prompt`; `description`, `agent_member_id` (empty string means Leader fallback), `enabled` (default `true`), and `triggers` (`schedule` or `webhook`) are optional.
- Manual/CLI (`job.trigger`), Leader (`factory_jobs action='trigger'`), and cross-Factory (`factory action='trigger_job'`) triggers accept an optional `member_id` override (resolved by member id, role, or name) and optional `input_note`.
- `_job_triggers.sync` reconciles enabled/disabled triggers with host Cron (`extensions/host.md`). `job.secret` reads or rotates a webhook trigger's signing secret through the host; secrets never enter Factory SQLite records.
- `job.list` and `dashboard.get` each read live trigger status once for the selected Factory's Jobs. Upcoming uses those same enriched Jobs. `include_triggers_status=false` skips the host read entirely. Only synchronization needs the global Job inventory.
- A webhook batch wakes the scheduler and publishes each committed Job Run even if a later request in the batch fails. Retrying the fire uses the saved receipts to deduplicate committed Runs.
- Job Runs (`factory_job_runs`) start `queued` and are admitted to `running` under the single Extension-wide `wip_limit` setting (default `0` = unlimited). Native chat reservations, including admitting and draining, and running Job Runs share the limit. A paused Factory queues automatic fires and resumes their admission when active.
- Inside a `fjob.*` Session, the worker receives `factory_job_status` (and never `factory_jobs`, `factory_settings`, or `factory_members`):
  - A status report (`needs_attention` with a question, `failed` with a reason, or `done` with optional summary) requests turn end. `_job_attempts.py` records the report separately from the outcome. Settle only after the matching Run and its owned continuations end. Failure or cancellation overrides a success report.
  - Ending normally without calling `factory_job_status` settles the run to `done`, reading up to 4000 characters from the completing Run's final answer as `summary`. The lookup pages outside the Factory lock until the requested Run is visible, leaving a missing or silent answer empty. Recheck the Job revision and current Run before settlement. For a longer result the worker writes the report alongside a `done` call with a separate 1-2 sentence dashboard summary. Cancelled or non-success Run outcomes settle to `cancelled` or `failed`.
- `before_model_request` refuses calls on runs already in a final state (`done`, `failed`, `cancelled`).
- `job_run.reply` persists a continuation against the specific waiting or failed attempt. The scheduler admits it under the same limits and current binding constraints. Cancel fences work and closes the group. A bound Session keeps a durable close deadline even when cancelled while waiting or queued for a reply. Retry a failed close on the deadline or at startup. Dismiss acknowledges a failure.
- A pre-47 Job binding can continue under equivalent access. The two new private Tools require explicit grants, so their absence from a legacy deny list still excludes them. Changes to the worker, Project, Tool, Skill or Permission limits fence the old Session.
- The Leader's `factory_jobs` Tool supports `list`, `get`, `create`, `update`, `delete`, `trigger`, `runs` (with optional `state` filter), `cancel`, `reply` and `result`.
- An unreadable saved Job or trigger leaves its existing host triggers intact and allows reconciliation for other Jobs. A rejected individual schedule leaves the other triggers eligible. An unavailable Cron catalog leaves Factory jobs and manual execution available. Trigger sync retries from the current inventory after 30 seconds under the Factory lock and prunes delivery receipts only after a successful read.
- A transient storage failure while scheduling queued work retains the scheduling request and rechecks durable admission state after 30 seconds. This includes the scheduling pass at startup and after a WIP limit change. The background scheduler owns the delay so lifecycle callbacks can return. A successful direct pass wakes it early to handle pending requests.
- Startup and scheduled reconciliation inspect admission evidence and the actual host Run. Recover interrupted transitions without resending committed inputs. A previous attempt cannot finish a successor.
- `activate_leader` defaults off on new and upgraded Jobs. Snapshot it for every origin when creating a Run. Successful standalone work with the switch on produces one review. The Leader records a disposition or transfers it to an assignment. One unresolved retry precedes a visible block. Linked work returns to the originating assignment regardless of the switch. Review provenance prevents direct cycles. Existing completed Jobs are never backfilled.

## Public `factory` Tool

- `_public_tool.py` exposes the `factory` Tool to ordinary Sessions for cross-Factory CRUD across all registered Projects:
  - Factories: `list_factories`, `get_factory`, `create_factory`, `update_factory`, `archive_factory`, `restore_factory`
  - Specialists (Members): `list_members`, `create_member`, `update_member`, `retire_member`
  - Jobs & Runs: `list_jobs`, `get_job`, `create_job`, `update_job`, `delete_job`, `trigger_job`, `list_runs`
- `list_runs` returns compact status and outcome fields. It accepts an exact Job name inside a selected Factory. `list_members` and `list_factories` accept `after` from the preceding page; an exact `factory_id` narrows `list_factories`. Public mutations require affirmative user or authorized-task input authority.
- Each trigger in `create_job` or `update_job` takes a `type` (`schedule` or `webhook`) and optional `id`, `title`, `schedule`, and `enabled` fields. The Factory generates omitted trigger IDs.
- Read, member, job, update, and archive actions resolve the target Factory from either `factory_id` or `project_id`. `trigger_job` queues a run with `origin: "public_tool"`.

## Attention and WebUI

Setup and Team use the SDK's shared Model picker with automatic routing. The page declares `model.list` for Model data, with favorites and invalidation supplied by the page client (`webui/extension-pages.md`). The management catalog keeps its CLI contract. On entry, the page refreshes that catalog even after restoring a Project list from view memory.

- The Job dialog rebases the draft on each newer dashboard revision, including the refresh after a rejected save. Previously saved values win conflicts with a warning. Other edits stay in place. Save submits only edited fields against that revision, treating trigger definitions as a single field and excluding live trigger status.
- Trigger status and webhook URLs follow the latest dashboard Job by trigger ID, even when the Job revision stays the same and the dialog has unsaved edits.
- The badge includes actionable Job questions and failures, required decisions, blocked assignments and reviews, and live host approvals. Optional questions stay discoverable without demanding attention. Permission requests link to the original Session. Notifications and page invalidations follow committed changes.
- Assignment notifications coalesce while pending and remember recent successful publications. A failed publication can retry on the next change. Resolving the condition, pausing or stopping the assignment, or archiving its Factory clears the suppression.
- `FactoryPage.svelte` routes: `/project/<id>` (uninitialized Project setup), `/factory/<id>` (Overview: full-height Leader Chat with `ContextUsageRing`, direct `openSession`, and `New Session` beside independent Dashboard panels for attention, running, upcoming, and final-state recent runs), `/factory/<id>/jobs` (Job CRUD, trigger editor, manual run), `/factory/<id>/team` (Leader + Specialist CRUD, `Edit Agent` profile link, and inline role & instructions editor without per-member raw tool/skill text fields), `/factory/<id>/settings` (name, remit, permission ceiling, pause/archive/restore), and `/job-run/<id>` (`JobRunDetail.svelte`: status, summary/question/reason, canonical Session embed, direct reply resume, cancel).

- `/factory/<id>/assignment/new` starts with a draft. `/assignment/<id>`, `/assignment/<id>/decision/<id>` and `/assignment/<id>/participant/<id>` open the current result, a particular choice or a participant Session. `AssignmentDetail.svelte`, `AssignmentReview.svelte` and `AssignmentBoard.svelte` share page state with Overview. Job details include resolved dispositions and assignment links.

## Agent-facing text

Before changing Factory Agent-facing text in assignment and Board modules, `resources/extensions/factory/_job_agent_text.py`, `_native_agent_text.py`, `_public_tool.py`, `_job_management.py`, `_native_values.py`, or `resources/extensions/factory/docs/usage.md`, read `extensions/factory-agent-facing-text.md` for sentence reasons. Update its row for every sentence you change and add one for every sentence you add.

## Verification routes

- Leader Chat, restart, assignment revisions, handoffs, recovery, private proposals and membership in `tests/resources/extensions/factory/test_factory_native_chat.py`, `test_factory_assignments.py`, `test_factory_extension_wiring.py` and `test_factory_board.py`.

- Jobs, Runs, and trigger receipts persistence: `tests/resources/extensions/factory/test_factory_jobs_store.py`.
- Trigger sync, webhook payload condensing, and fire deduplication: `tests/resources/extensions/factory/test_factory_job_triggers.py`.
- Job Run scheduling, WIP limit, normal completion, `reply_run`, `cancel_run`, startup reconciliation, and attention count: `tests/resources/extensions/factory/test_factory_job_execution.py`.
- Private Session Tools (`factory_job_status`, Leader `factory_jobs`): `tests/resources/extensions/factory/test_factory_job_tools.py`.
- Management operations (`job.*`, `job_run.*`, `dashboard.get`): `tests/resources/extensions/factory/test_factory_job_management.py`.
- Public cross-Factory `factory` CRUD Tool: `tests/resources/extensions/factory/test_factory_public_tool.py`.
- Extension registration, settings, and runtime routing: `tests/resources/extensions/factory/test_factory_extension_wiring.py`.
- WebUI Dashboard, Leader Chat, Jobs, Team, Settings, and Job Run detail: `webui/src/components/__tests__/FactoryPage.test.js`.

## References

Read these only when your task matches - not by default.

- Changing Factory Agent-facing text -> `extensions/factory-agent-facing-text.md`
