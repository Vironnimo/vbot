# load_tools Tool

`core/tools/load_tools.py` registers the internal Tool `load_tools(names)`. It returns the full definitions of On-demand Tools (`tools.md` -> Terms) as readable text, so an Agent whose `tool_loading` switch is on can call them correctly. The classification of On-demand Tools is `core/tools/on_demand.py` (On-demand Tools, below); how a load joins the prompt epoch is Chat's (`chat/request-building.md`). This file also owns the Tool `summary` that lists a Tool where its definition is not shown (Tool summaries, below).

## Interfaces

- Registration: `register_load_tools_tool(registry, prompt_blocks=None)`, called once at Runtime bootstrap (`core/runtime/_bootstrap.py`) with the Runtime's `ToolPromptBlockRegistry`; given one, it also registers the System Prompt block `tool:load_tools`: static, user-editable text (`LOAD_TOOLS_BLOCK_TEXT`) around `{generated:on_demand_tool_list}`, with `requires_generated` so it renders nothing while no On-demand Tool is listed (`prompts.md`). `internal=True`: it is never part of a Tool Access Policy, `tool.list` or the WebUI picker. The prompt definitions append it while one of their Tools is on demand (`prompts/contributed-blocks.md`). Chat also pins or announces it with the fixed `call_tool` transport on listed-only routes, including when nothing remains to load (`chat/request-building.md`).
- Inputs from the caller: `ToolExecutionConfig.loadable_tools` maps registry names of the On-demand Tools the call may load to their Model request definitions (after per-Model routing); those Tools are also in `input_contracts`, so an On-demand Tool is callable before it is loaded. `ToolExecutionConfig.unloadable_tools` names the On-demand Tools the Model was told it can load whose definition cannot be loaded now (Chat: `RequestState.unloadable_tools`, the epoch's Tools known by name only that the primary route does not offer now: not ready, or route-gated). The executor sets `ToolContext.offered_tools` to the listed Tools only (`input_contracts` minus `loadable_tools`), `ToolContext.loadable_tools` to the map and `ToolContext.unloadable_tools` to the names. A loadable Tool the Run's allowlist or live denial refuses (`context.can_call`) counts as unloadable. Reflection permits the loader through both gates while keeping each requested definition within its review scope (`automation.md`). The handler reads readiness hints from the registry it was registered with.
- Recording a load: the handler calls `context.record_loaded_tools(names)`; the call's owned effects (committed only for an `ok` result) pass `(tool_call_id, registry names)` to `ToolExecutionConfig.tool_load_registrar`. A failed call records nothing.
- Unknown-Tool failures list loadable Tools and listed internal Tools among the available Tools (`ToolRegistry._unknown_tool_message`).
- Chat: the Tool pin, the silent `loaded` note a successful call persists with its Tool Result, the `on_demand` note for a Tool that becomes loadable mid-epoch, and Compaction's handling -> `chat/request-building.md` -> Tool catalog per prompt epoch.

## On-demand Tools

`core/tools/on_demand.py::on_demand_tools` is the one classification Chat, `prompt.preview` and `scripts/tool_lab` share: every Tool except `load_tools`, the Session's granted Tools and the always-loaded Tools (the effective `always_loaded`, else the built-in set; the file edit Tools count as one). The `tool_loading` value it reads is already effective: each Agent part inherited from `defaults.agent.tool_loading` (`agent/configuration.md` -> `tool_loading`). The value's shape, the built-in set and the inheritance rule live in the import-light leaf `core/tools/tool_loading.py`, which Settings may import without pulling in the Tool registry. The built-in set includes `show_widget` so a design request can be answered directly. It includes `update_plan` because the plan is written before a task's first step, where a load would come too late (`tools/update_plan.md`). It also includes `skill_manage` next to `skill` and `memory`, so a Reflection review's write Tools are always listed: on 2026-11-15 DeepSeek V4.1 Flash (OpenCode Go) loaded `skill_manage` in a Skill review, then sent each patch under the listed name `skill`, which refused the arguments, and the review saved nothing. Built-in Agents, fixed Tool sets, Tool access `none` and temporary Agents have none. Routes whose Models need every called name in `tools[]` use the fixed `call_tool` proxy instead of native unlisted calls (`tools/call_tool.md`). Their on-demand classification still follows the Agent setting; loader and proxy are pinned even when nothing is currently left to load. `prompt.preview` uses the same live catalog, including transport Tools; `scripts/tool_lab` shows the Agent-level classification.

## Tool summaries

A Tool may register a one-sentence, Model-facing `summary` (`register(..., summary=...)`, also `api.register_tool` and live catalog declarations; at most 200 characters, whitespace collapsed). It lists the Tool where its full definition is not shown: the On-demand Tool list of the System Prompt and the `on_demand` Tool-change note. `tool_summary(tool, description=None)` returns it, else the first sentence of the description (the Definition Profile's when given): cut at the first `. ` or line break, whitespace collapsed, capped at 200 characters with an ellipsis. Every Tool an Agent can load on demand declares one: a few words naming what the Tool is for, such as `Manage the user's calendar.`, not a list of what it can do; the list is paid on every request, and the full definition arrives with `load_tools`. The first-sentence fallback serves only Tools whose opening sentence is already that short (`apply_patch`, `edit`, `write`), Live Tools (never on demand) and third-party Extension Tools without one. The MCP connection Tool's summary is its description heading (`MCP connection <id>: <about>.`), which a catalog change leaves alone. A summary naming another Tool uses its Model name. Coverage: `test_tools_registry.py::test_summary_lists_a_tool_by_its_declared_text_or_first_sentence`; `test_runtime_wiring.py::test_loadable_tools_declare_a_summary_unless_their_first_sentence_serves` keeps the fallback list exact.

## Result

Success content is text: the status lines, then one section per loaded Tool, then a closing line, separated by blank lines.

- One status line per requested name in call order, duplicates (after name matching) dropped: `- <name>: loaded`, `- <name>: already callable, also when your Tool list does not show it; call it by name` (a Tool the request lists, including one loaded earlier in the epoch once Chat lists it as known), `- <name>: listed, but cannot be used right now; continue without it` (an unloadable Tool; a Tool that is not ready and has a readiness hint gets ` (<hint without its final period>)` before the `;`), `- <raw name>: not available to load` (a name that matches no listed Tool). When some names were unknown and loadable Tools remain, the line `Tools you can load: <names>.` follows (Model-facing names, sorted).
- Section per loaded Tool: `Tool: <model name>`, `Description: <full description>`, `Parameters (JSON Schema): <compact JSON>`.
- Closing line when something was loaded: `Call the loaded Tools by name with normal Tool calls, also when your Tool list does not show them.`
- When no name was loaded or already available and at least one is unloadable, the call fails with `tool_unavailable` (nothing recorded): `Nothing was loaded.`, then the status lines as above.
- Refusals (`invalid_arguments`, nothing recorded): no name given -> `Nothing was loaded: the call named no Tool.`; every name unknown -> `Nothing was loaded: no Tool named "a" or "b" can be loaded.` Each continues with `Tools you can load: <names>. Call load_tools again with "names" set to the Tools the task needs from that list, for example {"names": ["<first>"]}.`; with nothing loadable now but unloadable Tools listed, with `No listed Tool can be loaded right now; continue with the Tools you can already call.`; with no listed Tool left to load, with `Every Tool you can use is already available; call it directly by name.`

## Argument Reading

Name matching uses `called_tool_name` against the loadable and listed Tools: registry or Model-facing name, case and separators ignored, namespace prefixes (`functions.`), other harnesses' names (`WebSearch`), one-edit typos. The argument normalizer accepts a bare list or text as `names`; the aliases `name`, `tool`, `tools`, `tool_name`, `tool_names`, `query`, `select`; text holding several names separated by commas, spaces or line breaks; Claude Code's ToolSearch form `select:a,b`; a JSON array written as text; quotes or backticks around a name; objects with `name`/`tool`. Within a selector, aliases must identify the same names. A contradictory selector, a repeated JSON key with conflicting values, or an unrecognized selector field with a meaningful value refuses the whole load. A call without names keeps `names: []` and gets the refusal that lists the loadable Tools.

## Conventions

Display: one identifier part listing the requested Model-facing names. Tests: `tests/core/tools/test_load_tools.py` (production dispatch: loaded sections, outcomes in call order, unloadable versus unknown names, tolerated call forms, refusals), `test_chat_loop_tool_definitions.py::test_a_restricted_run_keeps_load_tools_and_loads_only_the_tools_it_may_call` (Chat supplies unloadable Tools: refused by the Run, not ready) and `test_tools_execution.py::test_unknown_or_disallowed_tool_becomes_a_failed_result` (loadable and internal Tools in the unknown-Tool list).

## Agent-facing text

| Text | Reason |
|---|---|
| `Load Tool definitions from the on-demand list in your instructions.` | Points at the System Prompt list the names come from, so the Agent can find its Tool without guessing names. |
| `Request the ones this task needs together.` | Batches needed on-demand definitions in one turn without requesting Tools already listed in full. |
| `names`: `Names of the Tools to load, exactly as listed.` | Pins the source of valid values to the listed names. |
| `- <name>: loaded` / `already callable, ...; call it by name` / `not available to load` | Batch result: each name's outcome by position, so the Agent knows which calls it can now make and does not reload a listed Tool. |
| `also when your Tool list does not show it` (status line and closing line) | A loaded Tool stays out of the Provider Tool list on most routes (`chat/request-building.md` -> Request Tool list). On 2026-10-29 DeepSeek V4.1 Flash loaded `background_tasks`, did not find it in its Tool list, concluded it could not call an unlisted function and loaded it five more times; `already available; call it directly` did not answer that doubt, and a destructive background command it meant to stop kept running. The clause stays true on routes that do list loaded Tools. |
| `- <name>: listed, but cannot be used right now (<hint>); continue without it` | A listed Tool that is not ready, not offered on this route or refused by the Run: says the name was right, so the Agent does not retry other spellings, and gives the next action; the readiness hint names the cause the user can fix. |
| `Nothing was loaded.` (failure `tool_unavailable`) | Without it a call that loaded nothing would read as `ok`. |
| `No listed Tool can be loaded right now; continue with the Tools you can already call.` | Replaces the `Every Tool ... already available` sentence while listed Tools remain that cannot be loaded now, which that sentence would deny. |
| `Tools you can load: <names>.` | After an unknown name, the valid values for a follow-up call. |
| `Tool: ...`, `Description: ...`, `Parameters (JSON Schema): ...` | The full definition in the order a Tool list shows it, readable without escaped JSON. |
| `Call the loaded Tools by name with normal Tool calls, ...` | Prevents calls routed through `load_tools` or another wrapper. |
| `Nothing was loaded: the call named no Tool.` / `Nothing was loaded: no Tool named "<name>" can be loaded.` | States that nothing changed and why, with the rejected value. |
| `Nothing was loaded. Unknown selector field ... Pass the Tool names as a list of strings in names.` | A malformed entry beside a valid name used to disappear while the load succeeded. The refusal gives the canonical representation. |
| `Call load_tools again with "names" set to the Tools the task needs from that list, for example {"names": [...]}.` | The next call in copyable form. |
| `Every Tool you can use is already available; call it directly by name.` | Stops retries when no listed Tool remains to load. |
| Block `## Tools Loaded on Demand` | A heading the Agent can find the list under again. |
| Block `You can also use the Tools listed below, but their definitions are not in your Tool list.` | Says the listed Tools are usable, so the Agent does not treat them as unavailable. |
| Block ``Before you call one of them for the first time, load its definition with `load_tools`.`` | The required next action, and only once per Tool. |
| Block `Load all Tools a task needs in one call.` | Keeps extra Model turns low. |
| Block entries `- <name>: <summary>` | The Model-facing name to call and a few words to decide whether the task needs the Tool. The words are the Tool's own `summary` (Tool summaries, above), shorter than a description's opening sentence because the list is paid on every request. |
| `on_demand` note ``Tool <name> is now available: <summary> Load its definition with `load_tools` before you call it.`` | A Tool enabled mid-epoch is not in the pinned block; the note gives the same facts and next action. |

### Proxy result variants

When the admitted Tool list contains `call_tool`, a successful load ends with
`Call a loaded Tool through call_tool, using its name and arguments.` An
already known definition says `already callable; call it directly when your Tool
list shows it, otherwise through call_tool`; a refusal with nothing left to load
says the same for every Tool. Both name the two ways because the known Tools
mix listed ones with unlisted ones, and sending a listed Tool through the proxy
cost an extra wrapper. Direct-call routes
retain their existing texts. These sentences prevent the Model from calling a
loaded name that its wire Tool list cannot expose (Coder Session, 2026-11-05).
The System Prompt's existing load-before-use block remains valid for both paths.
