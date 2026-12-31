# Project Tool

The `project` Tool lets an Identity Agent load a registered Project's current instructions, path, and Skill catalog before working there. It changes no execution identity or Working Project.

## Ownership and definition

`core/tools/project.py` owns the definition, handler, errors, result framing, and display. `ProjectStore` supplies Project records, `SystemPromptManager` renders files and Skills, and Runtime supplies effective Project Skills and shared `FileReadState`. Lookup, rendering and stamp capture run through the cancellation-safe Tool worker boundary. Chat uses the ordinary persisted Tool Result as the context carrier. For Python, `FileReadState` records the reads when that result is persisted, so a withheld response grants no read authority.

The open model schema has one required string, `project_id`. A `ToolDefinitionProfile` appends registered ids and display names in the user's Project order as `- id: Display Name` (only `- id` when equal). Display names collapse whitespace. The list identifies Projects without checking repository reachability or granting access to their files. Profile identity depends on the rendered choices. An unreadable catalog keeps the Tool visible and says the list is unavailable; an empty valid catalog says no loadable Projects are available. Catalog failures and recovery log once per condition transition.

There is no `tool:project` System Prompt block or registration. The Tool description carries when to load and to wait for the result before dependent calls. Chat pins its definition and announces changes to `parameters.project_id` through the existing Tool-change mechanism, once per change; the pinned System Prompt and native Tool list stay unchanged until the next prompt epoch. Existing Sessions retain an old prompt block for their current epoch under the generic pin contract. Coverage: `test_project_choices_belong_to_the_tool_not_the_system_prompt`, `test_chat_prompt.py::test_dynamic_blocks_stay_pinned_and_each_change_is_announced_once`.

## Calls and results

- Common normalization accepts `project`, `id`, `name`, and `project_name` as field aliases; conflicting fields fail. Unknown fields follow the common rule (`tools.md`); meaningful switches such as `force` are refused before loading. Project ids are exact, including case. Similar names are suggestions only; loading instructions and activating Skills never uses a guessed target.
- Success retains `status: "loaded"`, `project_id`, `project_path`, and `content`. The content contains a short preamble, instruction files, and Skill names/descriptions, each once. All filesystem paths use shared Model-facing forward slashes. Shell guidance applies only to work in this Project and names the host's shell Tool only when callable; file guidance and `skill` guidance are also conditional on this Run's Tool access.
- When the Agent's `project_memory_enabled` and the loaded Project's `memory_enabled` are both on, `content` also includes its shared Project Memory and identifies the Project. This read does not require the `memory` Tool, respects the Memory prompt budget, and stamps only the fully included Memory file. Project disablement and anchor reads run under the Project owner's configuration guard.
- Every fully included instruction file is stamped read with the metadata captured before reading its bytes, never the later state at result assembly. Missing, unreadable, non-UTF-8, and oversized files are not stamped. A successful partial load reports every omitted configured file, including an explicitly listed `AGENTS.md`. A repository with no discovered or configured instructions loads without a warning. Oversized files keep the shared 128 KiB notice and conditional `read` hint, without duplicating that notice in the warning.
- Under Permission Rules the explicit Project folder is preflighted as a filtered recursive scope before any status check; a refused instruction file is never opened and is reported in `data.note` (`Not included: <path> is refused by the permission rules. ...`). Loading never changes the rules or the working directory.
- Display shows `Project Context loaded.` with the path, any partial-load warning, and `data.content` by reference. Failures show their actionable error.
- Chat recovers the latest successful activation from `data.status == "loaded"` and `data.project_id` (`core/sessions/history.py::project_tool_context_id`). A partial success still activates the Project's effective Skill set. A failed Tool call keeps the previous activation. If a successfully loaded Project later becomes unavailable, Chat retains its id for Skill calls and leaves the active registry empty until it can resolve that Project again. The same fallback during automatic Compaction keeps the new epoch's Working Project, SOUL and Memory pins current.

When either the Session or the Project uses SSH, loading requires the same SSH host, directory and platform on both sides, and Full Access before reading the Project configuration snapshot. Each load refreshes the remote instructions, pins their snapshot through rendering, and shares the SSH resolution scope with Skill discovery. `project_path` and shell guidance use the remote host's path spelling and shell.

## Errors

All handler failures say no new Project Context was loaded, identify the input or Project, and give a next step. OS text, validator diagnostics, and internal exception details remain in logs.

- `invalid_arguments`: an empty id returns the same live choices or catalog recovery as an unknown id. Missing/type/conflict/unknown-field errors use common dispatch validation.
- `project_not_found`: invalid or unknown id; up to three nearby id/name choices, otherwise sample choices and a pointer to the full parameter list. If listing fails, report unavailable choices rather than claiming no Projects exist.
- `project_identity_required`: direct calls from Config/Project Agents; use the Working Project context or a Session in the intended Project.
- `project_work_location_mismatch`: the Session and Project work in different locations, or the caller lacks authority for the SSH Project. No repository is read. Ask the user for a Session in the intended Project.
- `project_path_missing` / `project_path_not_directory`: restore the repository or correct its configured path.
- `project_configuration_invalid`: invalid or incompatible stored configuration; repair or restore it and load the same id.
- `project_access_denied`: restore the vBot server's read access.
- `project_io_error`: storage failure; known transient POSIX/Windows errors allow one retry after recovery, other failures ask to restore storage access.
- `project_load_failed`: unexpected internal failure; retry once, then report it for log inspection. Only transient I/O and unexpected internal failures are retryable.
- `project_memory_unavailable`: an enabled Project Memory could not be read. Use the same storage and access guidance as other Project reads. Only content failures require repair or restoration in Project settings. No new Project Context is activated by this failure.

Coverage: `tests/core/tools/test_project.py` dispatches through the production registry and shared renderer, including partial reads, permission-sensitive guidance, strict ids, configuration failures, transient storage errors, and unavailable catalog recovery.

## Invariants and interfaces

- `identity_agent` is the declarative visibility/dispatch constraint; `project_tool_configurability_reason` keeps it out of the Team override editor. The handler also refuses direct Project-Agent calls.
- Loading changes no cwd, Working Project, default Project, Workspace, Session ownership/addressing, configured permissions/Skill allowlist, or Prompt-Epoch Catalog. It activates the Project's complete effective Skill set for the Identity Session, including when its personal Skill allowlist is empty; Project disables and shared-Skill opt-ins remain authoritative. A later successful load replaces that activation. Chat changes the Run-local registry only after persisting success, and later Runs recover it from history. Compaction's catalog still derives from the admitted Working Project/private scope.
- Calls may run in parallel with independent reads (`parallel_safe=True`); dependent calls must wait. No file or shell call implicitly loads Project Context. Repeated explicit loads refresh live configuration and instructions. File work uses absolute paths; each one-shot shell call targeting this Project sets `workdir` to `project_path`.
- `register_project_tool(registry, projects, get_renderer, list_project_skills, file_state, memory_service)` registers the Tool. `make_project_handler(...)` builds its handler. `SystemPromptManager.render_project_files` and `render_project_skills` own shared presentation; the Tool supplies `ToolContext.can_call` to both and read/issue observers to the file renderer. `MemoryService.read_prompt_scopes` supplies the bounded Project Memory rendering.

## Agent-facing text

| Sentence or start | Failure prevented and evidence |
| --- | --- |
| `The Project changed while it was being loaded. Call project again.` | The approved folder no longer matches the Project, so a fresh call must prepare its current target. |
| `This Project uses a different working location. Ask the user to start a Session in that Project.` | F4: identifies the Session choice that can grant the intended location. Retrying the Tool or changing filesystem permissions would leave the same mismatch. |
| `Load a registered Project's instructions, path, and Skills before working there. Your Working Project starts loaded.` | F1/F6: load before repository work to get its rules. The initial Working Project needs no extra call. Its Skills can be loaded again after switching. User-approved move from the dedicated prompt block (2026-10-14). |
| `Wait for the result before dependent calls. Your working directory stays unchanged.` | F3: a sibling call cannot use instructions/path before the result, and loading is not a directory switch. |
| `ID of the Project to load. Available Projects:` | F2/F6: supplies exact input values without a list call; ids/names replace the path-bearing System Prompt catalog (user decision 2026-10-14). Empty/unavailable alternatives distinguish absence from failed discovery. |
| `Load context for a registered Project.` | F1: the on-demand summary distinguishes context loading from Project creation or management. |
| `Project Context loaded for ... Follow the files below when working in this Project.` | F4: identifies success and instruction scope; the second sentence appears only with included instructions. |
| `For file work in this Project ... For shell work in this Project ...` | F3: returned paths do not change file resolution or one-shot shell cwd; wording stays scoped to this Project and callable Tools. |
| `Project Skills now resolve from this Project. This replaces the previous Project Skill context.` | F3: later Skill loads follow the last success; replacement is mentioned only when a previous Project differs. |
| `To use your Working Project's Skills again, load ...` | F3: returning to the original directory does not restore its active Skills after a foreign Project load. The result gives the exact Working Project id when there is one. |
| `Skills for Project ... - load one by name with the skill Tool` and `(your own Skill takes precedence)` | F2/F3: list Project-granted names with the description the next activation actually uses. The caller's Skill restrictions and package precedence apply. Mark a personal or shared Skill that shadows a Project-granted name. Loading guidance appears only when `skill` is callable. |
| `Some Project instruction files were not included. Not included: ...` | F4/F5: a partial success must not imply unreadable rules were seen. Dispatch tests cover missing, denied, non-file, encoding, I/O, and oversized inputs. Each notice names its recovery; oversized details remain in their shared file notice. |
| `If these instructions are needed, restore the file and reload the Project.` | F4: an absent configured file can be intentional, including a previously seeded `AGENTS.md`. Restore needed instructions or remove an unwanted configuration entry. |
| `Not included: <path> is refused by the permission rules. If the task needs it, tell the user.` | F4/F5: a partial load must not imply the refused rules were seen; reading the file elsewhere is refused too, so only the user can change it. |
| `Retry this load once after the storage or connection is available` / `Restore read access for the vBot server` | F4: a blocked Project Memory read needs the same bounded retry or access recovery as a blocked repository read. File repair cannot fix either. |
| `No new Project Context was loaded. ...` plus the cause and next step | F4/F5: failures neither claim success nor imply unknown side effects. Distinct errors above direct id repair, configuration/path/access repair, or one retry followed by reporting the failure. |
