# call_tool

The fixed transport Tool through which every Agent calls a Tool its request's
Tool list does not show: an On-demand Tool it loaded, or a Tool enabled during
the Session. Many Models call only names in their Tool list, so no route relies
on unlisted native calls. `core/tools/call_tool.py` owns its definition and
delegates to the existing `ToolContext.call_tool`; Chat owns the prompt epoch,
child dispatch and persistence (`chat/request-building.md`, `tools/registry-dispatch.md`).

## Contract

- Internal, catalog-hidden and never on demand. Every Agent whose Tool access
  is not exact and not `none` can use `call_tool`. An epoch pins `call_tool`
  (and `load_tools`) from its first request when On-demand loading is on or an
  app is offered, even when all Tools are already loaded
  (`chat/request-building.md` -> Tool catalog per prompt epoch). When neither
  applies, the initial pin and previews omit `call_tool`, and
  `ToolEpochView.plan` adds it dynamically if an unlisted Tool or app becomes
  available later in the epoch. Tool access `none` offers neither. An offered
  app needs both transports even with On-demand off or exact selection. Exact
  access still requires explicit action grants. The Agent's loading choice and
  always-loaded selection decide which ordinary target definitions are listed
  directly.
- A Model call whose arguments contained an unpaired Unicode surrogate is refused before forwarding, so replacement characters from Session history cannot enter the target call.
- `name` and object `arguments` identify one target call. Only `name` is
  required: `arguments` may be omitted, and `null` or `""` count as omitted.
  Shared repair accepts `tool`/`tool_name` and `args`/`parameters`/`input`. Fields
  beside `arguments` are target parameters and move into it, including empty
  values and `request` beside an explicit name. A `request` object can wrap
  the target name instead. A parameter sent both ways forwards once if its JSON
  value agrees, or refuses the call if it differs. Target arguments then pass into the ordinary target-specific
  validation and repair.
- The proxy grants no authority, so no Run denial covers it or `load_tools`
  (`TOOL_TRANSPORT_NAMES`, `ToolContext.tool_denial`): a Reflection Run or Channel
  member reaches exactly its allowed Tools, each checked on its own. Targets
  retain contracts, Session Grants,
  live denials, Permission Rules, Extension hooks, cancellation and durable
  Results. The proxy keeps the normal bounded Model projection of MCP results, rather than Python raw data. It returns the target envelope directly; request media is
  re-correlated to its outer Result. History also retains the named target as
  child activity, outside Model Context, as for Python calls.
- The parent inherits its target's scheduling policy, including file change
  ordering (`tools/registry-dispatch.md` -> Concurrency and blocking work).
  A call naming no known target stays serial.
  Chat dispatches the target in a separate child batch with its own capacity.
  Repetition advice observes the target, skipping the wrapper.
- `parent_tool_name` is a host-authored child execution fact. Python may start
  through the proxy, but Python cannot recursively execute Python; a nested
  proxy call is refused. No separate Python process implements the proxy.
- Stop of the proxy cancels its active target as a per-Tool stop, including before child creation or callback registration; it never becomes a Run cancel.
- Skill bodies use the existing typed activation note once. The outer proxy Result keeps activation metadata only, so Skill instructions expire normally at Compaction. A Project load outside a Project keeps its body in its note the same way.
- The Run timeline shows one row per reached target, marked `proxied`; the parent row remains only for a call that reached no target (`chat/timeline.md`).
- A load routed through the proxy records definitions only with the visible
  successful outer Result. Ordinary Python loads remain unannounced to the Model.
- An epoch whose pin lacks `call_tool` (a fully listed epoch with On-demand off
  and no apps, or a Session older than the proxy) gets it, and `load_tools`
  where needed, through Tool-change notes once a Tool exists that the pin does
  not list; a fully listed epoch keeps its `tools[]` until then
  (`chat/request-building.md` -> Fixed proxy transport). Target additions never
  expand a proxy epoch's `tools[]`.

## Agent-facing text

The fixed definition replaces listing every target.

| Text | Reason |
|---|---|
| `Call a Tool your Tool list does not show, such as one whose definition you loaded or one enabled during this Session.` | States when the proxy is the way: on-demand definitions and a Session Grant such as update_goal arriving after creation. Names no `load_tools`, because Agents without On-demand Tools also have `call_tool`. Replaces `Call an available Tool using its name and arguments. Use this for Tools loaded with load_tools or announced in this Session.` (2026-12-08). |
| `Call Tools in your Tool list directly.` | Keeps Agents from routing listed Tools through the proxy, which adds a wrapper to every call. |
| `The Tool name from its definition.` | Names the source of a valid target rather than inviting invented operations. |
| `The target Tool's parameter values, as its definition describes them. Omit when it needs none.` | The Agent follows the target schema and can also call a Tool whose defaults cover all its parameters; "parameter values" matches the wording of the load_tools result and the Tool-change notes. |
| `<field> has different values inside and beside arguments. Send the intended value once, inside arguments.` | The two payload values disagree. The message identifies the parameter without exposing the payload. |
| `Provide one JSON argument object.` / `Provide one call with name and arguments.` | Invalid JSON text or excessive wrapping needs a fresh call carrying one target. |
| `Nothing was run.` | A refused nested proxy or missing Run causes no target effects. |
| `Set name to the target Tool, not call_tool.` | Repairs recursion without another recursive example. |
| `Inside Python, call the target with tools.<name>(...).` | A Python caller already has the direct client; another proxy adds no capability. |
| `The user stopped this Tool call.` | An early parent stop prevents creating or executing a target. |
| `call_tool needs an active conversation Run.` | Explains the missing dispatch context for callers outside Chat. |

Reading a search definition means `name=web_search` with its query object;
finishing a granted goal means `name=update_goal` with the checked status.
An unavailable or refused target retains its normal failure and changes nothing.
Loader result wording belongs to `tools/load_tools.md`; added/changed Tool
reminders belong to `chat/request-building.md`.

## Verification

`tests/core/chat/test_tool_proxy.py` covers target authority, validation, request
media, repetition, Python and recursion through production dispatch.
`test_chat_loop_tool_definitions.py` covers load/call with fixed request Tools;
`test_chat_goal_session.py` covers Agent creation and a manual goal in an
already-running epoch without creation access.
