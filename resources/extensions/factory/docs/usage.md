# Software Factory

Software Factory gives each registered Project a permanent team—one **Leader** Agent and optional **Specialist** Agents—plus recurring or on-demand **Jobs** and a **Dashboard** (`Software Factory` page).

## Team: Leader and Specialists

- Each Project has at most one Factory, created with an existing personal Agent (`leader_agent_id`) or a new Leader (`leader_name`, `leader_model`).
- **Leader:** Chats with the user in the Project overview, orchestrates work, and manages the Factory's Jobs through its private `factory_jobs` Tool.
- **Specialists:** Factory members with a `name`, `role`, `instructions`, and optional `model`. A member created by the Factory belongs to that Project's team; open **Team -> Edit Agent** in the UI to change its Agent profile settings (name, Model, thinking effort).
- Retiring a Specialist assigns their Jobs back to the Leader and keeps the original member on historical Job Runs. Archiving stops triggers and cancels active work. Open the Project and choose **Restore Factory** to return it to the paused state.

## From a rough idea to a result

- Start in Leader Chat or open a new assignment for a separate conversation. Tell the Leader whether you want concepts, prototypes or a finished change, or leave the choice to the Leader.
- The Leader can ask the same permanent Specialist for independent proposals with different Models and thinking levels. The private Factory Board keeps drafts separate until the Leader shares selected versions for discussion.
- Each assignment keeps its brief, result versions, evidence and open decisions. Choose an option or request changes against the version you reviewed. Optional questions can wait while work continues. Permission requests still belong to the original Session.
- A repository handoff identifies both refs and full commit IDs for manual integration. Check the current revisions and follow the Project's rules before merging.
- Pause keeps the work for later. Stop ends the assignment. If the Leader cannot make progress, inspect the waiting reason and resume or send a new message.

## Jobs, Triggers, and Runs

- **Jobs** define reusable work: `name`, `prompt`, optional `description`, assigned `agent_member_id` (defaults to the Leader when omitted), `enabled`, and `triggers`.
- Turn on `activate_leader` to have the Project Leader review successful standalone Job Runs. It defaults to off. Each Run uses the setting in effect when it was queued. The Job Run shows the Leader's conclusion or the assignment created from it. Work commissioned from an assignment always returns to its Leader.
- **Triggers** on a Job can be:
  - `schedule`: cron expressions (e.g. `0 9 * * 1-5`), intervals (`every 2h`), relative delays (`in 30m`), or ISO timestamps.
  - `webhook`: generates a webhook URL and signing secret; incoming deliveries create Job Runs with condensed event details.
- A paused Factory still accepts enabled schedule and webhook triggers. Their Job Runs wait on the Dashboard until you resume the Factory.
- **Job Runs** move through `queued` -> `running` -> `done` / `needs_attention` / `failed` / `cancelled`:
  - A worker's final answer marks the run `done` and supplies its dashboard summary. For a longer report, the worker writes the full result in the Session alongside a `factory_job_status` call with `status="done"` and a separate dashboard summary.
  - To pause for user input, the worker calls `factory_job_status` with `needs_attention` and a `question`. For a failure it sends `failed` and a `reason`.
  - Runs in `needs_attention` notify the user and wait on the Dashboard until answered or cancelled.

## Public `factory` Tool

Any Agent with the `factory` Tool can manage Factories, Specialists, and Jobs across all Projects:

- **Factories:** `list_factories`, `get_factory`, `create_factory`, `update_factory`, `archive_factory`, `restore_factory`
- **Members (Specialists):** `list_members`, `create_member`, `update_member`, `retire_member`
- **Jobs & Runs:** `list_jobs`, `get_job`, `create_job`, `update_job`, `delete_job`, `trigger_job`, `list_runs`

Read, member, job, update, and archive actions accept either `factory_id` or `project_id` to identify the target Factory. `trigger_job` queues a run with `origin: "public_tool"` and accepts an optional `member_id` override (id, role, or name) and `input_note`.

## CLI and Operations

Use `vbot extensions operations factory` to inspect the full operation catalog and `vbot extensions run factory <operation> --help` for flat CLI arguments.

```bash
vbot extensions run factory factory.list
vbot extensions run factory factory.create --project-id <project-id> --leader-agent-id <agent-id>
vbot extensions run factory member.create --factory-id <factory-id> --name Reviewer --role reviewer --request-id <id>
```
