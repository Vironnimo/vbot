# vBot Python Extension SDK

`vbot-extension-sdk` provides a versioned authoring namespace and self-contained
type declarations for Python Extensions. The server and every Desktop package
already include `vbot_extension_sdk`; an Extension does not install it into the
managed dependency environment. Python 3.14 is the supported interpreter.

## Author outside the application

Copy `resources/sdk/vbot_extension_sdk-52.0.0-py3-none-any.whl` from any installed
vBot package into your authoring environment:

```bash
python -m pip install --no-deps ./vbot_extension_sdk-52.0.0-py3-none-any.whl
```

The wheel contains no application Runtime and requires no third-party packages.
Editors and type checkers use its `.pyi` files without a vBot source checkout.
Importing SDK version metadata works independently. Accessing runtime classes,
executing an Extension, or calling `require_api()` requires the matching installed
vBot host. A missing host raises `HostUnavailableError`; installing this wheel is
not a way to run vBot or its adapters independently.

The public imports are:

| Namespace | Contracts |
|---|---|
| `vbot_extension_sdk` | `ExtensionAPI`, `ExtensionHost`, operations, services, subscription handles, hook decisions, interactions, settings and databases |
| `vbot_extension_sdk.providers` | `ProviderAdapter`, Model/configuration values, wire profiles, reasoning and transport errors |
| `vbot_extension_sdk.channels` | `ChannelAdapter`, configuration, factory/context, conversation engine/transport, routing facts, attachments and content blocks |
| `vbot_extension_sdk.tools` | `Tool`, `ToolContext`, errors and result envelopes |
| `vbot_extension_sdk.commands` | command outcomes, feedback and Run requests |
| `vbot_extension_sdk.desktop` | independently versioned native registration, capability and execution contracts |

These values are aliases of the host's existing owners, so subclass checks and
exception handling use the same class identity as built-ins. Importing the root
or native namespace does not load Providers, Channels or the server. Opaque host
capabilities outside these contracts remain typed `Any`; use `host.services`
for product integration instead of navigating internal Runtime objects.

The checked public contract is the exported namespace plus its declarations,
not every implementation member reachable on an aliased class. `ExtensionOperations`
comes from `api.operations`; `ExtensionCommandContext` comes from a command
callback. Their authoring types intentionally reject direct construction because
the host supplies private wiring. Other declared constructors remain callable.

Synchronous Hooks, Commands and Tool handlers share four worker threads per
Extension name, including across reloads. Other Extensions and built-in Tools
use independent workers. Async handlers run on the serving Event Loop and must
yield while waiting for I/O.

## Version contract and migration from API 31

The SDK version is `52.0.0`, and `API_VERSION` describes the SDK's server contract.
Declare `"api_version": 52` in `extension.json` for Extensions using the new
contract. The host refuses newer requirements before registration. Existing API
31 manifests and `core.extensions` imports remain supported. Change imports to
the SDK without copying classes or adding adapter wrappers. The host and SDK
must provide the same API generation when running separately installed SDK code.

API 52 supports quoted forwards on Channels. Before buffering forwarded text
or a caption, call `await engine.reject_forwarded_secret(conversation, text)`
with the visible text stripped of any platform-specific Command address.
Stop processing that message if it returns true. For other forwarded text,
pass `allow_commands=False` and the quote as `rendered_text` to
`handle_inbound_text`. For media, `render_observed_caption(message, caption)`
can supply the quoted caption for passive group observation. The engine still
uses the visible text and captions to decide whether to respond.

API 52 also declares `Database.read(admission_patience_s=...)`. A worker
can wait up to that many seconds for an available connection before starting
the read. The default remains zero. The transaction itself runs once.

API 51 lets Channel adapters pass a declared character set to
`content_blocks_for_attachment(record, text_encoding="iso-8859-1")` or
`FileBlock`. The helper keeps this preview setting for `text/plain` and
`application/octet-stream` files. The stored bytes and media type stay unchanged.

API 50 supports live Tool catalogs through `api.operations.replace_tools`.
An async `catalog_refresh(context)` on the parent makes it an access and
discovery entry. An explicit app search can refresh its catalog. The Model
calls the permitted deferred followers. Use `search_kind` (default `tool`)
to distinguish actions from supporting entries and `search_terms` for
searchable text that stays outside the Model's Tool definition. The optional
`context.catalog_allowed_tools()` returns current access after a refresh.
Recheck the caller's authority when executing a selected action.

The parent's optional async `background_tasks(context, arguments)` callback
participates in the shared `background_tasks` Tool. For `list`, return a
successful Tool result with a `tasks` array in its data. For `status`, `read`
or `stop`, return a Tool result for a visible ID owned by this catalog. An ID
without an action reaches the callback as `status`. Return `None`
for other IDs so the host can check the next catalog.

API 49 adds optional `zdr: true` to Model entries in `await host.catalog()`
when the Provider reports Zero Data Retention. Omit the indicator when absent.
Set `ProviderConfig.zdr` only for an explicit declaration covering every Model,
Connection and Account. For Model-specific declarations, an Adapter can supply
a boolean `metadata.<provider>.zdr` using the Provider id with hyphens replaced
by underscores. A Model declaration takes precedence.

API 48 adds `await host.set_credential_async(key, value)` for async callbacks.
An empty value removes the stored credential. The host writes off the Event Loop
and refreshes live credentials before propagating cancellation of an admitted
write. Synchronous callers can still use `host.set_credential(key, value)`.
Pass `expected=""` to the async call to require a free name in the store and
process environment. Pass the previous stored value as `expected` to replace
or remove it only if every stored spelling still matches. The host checks the
condition in the write transaction and returns `False` on a mismatch or
`True` on acceptance.

In the same version, `api.register_provider` rejects invalid OAuth Provider
and Connection id pairs. Use ASCII letters, digits, underscores and hyphens,
start each id with a letter or digit, avoid `--` and never end a Provider id
with a hyphen. The pair must leave room for a named Account in the Secret
Store. Rename pairs that collide with another registration under the original
hyphenated key, such as `a-b:c` and `a:b-c`.

`ToolContext.temporary_agent` identifies calls by a temporary Agent, including
in a Project Session. The new constructor argument is keyword-only and defaults
to `False`, preserving existing positional calls and class patterns.

API 47 adds [operator input in owned Sessions](#operator-input-in-owned-sessions),
explicit private Tool grants, operator-only management operations and
caller identity for exported Services.

API 46 distinguishes personal reminders from appointments in Calendar results.
Extensions can check an Automation's eligibility and convert it in place with
`automation.convert_to_reminder`.

API 45 unifies the application Services for Automations under `automation.*`.
For example, list Automations with `await host.services.query("automation.list")`.
Replace calls to the former `cron.*`, `input.*` and `bootstrap.*` Services
when updating an Extension. Program and server-start Automations can be
configured by the operator.

API 44 removes the `execution_slot_required` argument from `Tool`. Extensions
constructing a `Tool` directly should pass its subsequent optional fields by keyword.

API 43 accepts `constraints=("local_working_directory",)` on `api.register_tool`. Use it for Tools that require the server filesystem or desktop. SSH Runs omit those Tools and refuse a call even if its Session had previously loaded it. `ToolContext.record_worked_paths` accepts `PurePosixPath` for paths worked on through SSH.

A single string in `constraints` names one constraint. Use a tuple or list for compatibility with early API 43-45 builds that incorrectly split a string into characters.

API 42 adds `agent_defaults` to the result of `await host.catalog()`.
Use `tool_access` and `allowed_skills` as starting selections for records
your Extension owns and persist the selections with each record. When an
Extension creates an Identity Agent without these fields, the Agent store
fills them from the creation template. `thinking_effort` reports the live
shared default.

API 41 adds `host.protected_data` to seal and open opaque bytes by Extension and record identity. Call these blocking methods on a worker and seal before opening a write transaction. A cached Computer capability checks the current Extension registration on use. `write_profile_assignment` coordinates Extension-owned Permission Profile assignments with profile deletion.

API 40 adds live Permission Profile references to `TemporaryAgentConfig`. Choose a name from `host.catalog()["permission_profiles"]` as `permission_ceiling_profile` to limit the participant alongside its own rules and any existing ceiling. A participant without an Agent profile or inline rules can select its own `permission_profile` or set `inherit_permission_defaults=True` to use the global Agent rules.

API 39 adds `host.identity_agents.profiles(agent_ids)` for batch profile reads. A page can open the standard Agent editor in place and bind edits to the intended Agent incarnation. The host catalog identifies Extension-owned profiles.

API 38 lets a page register clickable references in a hosted Session view.

API 37 adds hosted Session views and page-initiated specialist chats. Register a
profile in Python and open its owner-local id from the page. For example, a
calendar Extension with an existing private `calendar_lookup` Tool can declare:

```python
def register(api):
    api.register_app_chat_profile(
        "event-help",
        name="Event assistant",
        instructions="Answer questions about the selected calendar event.",
        tools=["calendar_lookup"],
        tool_settings={"calendar_lookup": {"include_archived": False}},
    )
```

The role is the Agent's body. The default additional blocks are Tool Guidance
and System Reminders. Pass `prompt_blocks` to select other block ids and
`skills` to select explicit Skills. `model` overrides the default Agent Model
for this profile. A fresh installation with no default uses the Model chosen
during setup. Open it with `client.openSpecialist("event-help")` in the
Extension page. See the [WebUI SDK](../../webui/extension-sdk/README.md) for
sending view context and embedding a participant Session.

`tool_settings` supplies settings by selected Tool name. A custom Tool reads
its block through `context.tool_settings` and implements the supported options.
The profile cannot add permanent Bash environment grants.
Select each follower Tool and at least one Tool it follows to include it.

Pass `permission_ceiling` to impose the same Permission Ceiling as an
owner-managed `TemporaryAgentConfig`. It accepts expanded inherited layers,
as produced by `PermissionBoundary.to_ceiling_dict(source="extension")`.
For example, the following ceiling limits a selected Shell Tool to `git status`
under the usual command and approval checks. Set `workdir` to an absolute path.
The Shell Tool can use that directory by passing it as its own `workdir`.

```python
from pathlib import Path

ceiling = {
    "layers": [
        {
            "source": "extension",
            "workdir": str(Path(__file__).resolve().parent),
            "read": "work_area",
            "write": "scratch",
            "commands": "listed",
            "web": "listed",
            "allow": ["Shell(git status)"],
            "deny": [],
        }
    ]
}
```

The ceiling applies alongside the operator's default Permission Rules captured
at creation and any Session overrides. Delegated Runs inherit the effective
boundary. Editing a profile's Tool settings or ceiling requires a new conversation.

API 35 adds `client.openAgent(agentId)` to the page bridge for opening the regular Agent editor.

API 34 adds `host.execution_usage_changes` for incremental, owner-scoped settled
Usage snapshots. Carry its `ledger_id` and `revision` cursor between reads; a
restore resets the cursor, and `more` indicates another bounded page. Group
snapshots retain exact integer `cost_nano_usd` for budget aggregation.

API 33 adds `catalog().tool_activations`, the complete non-private follower graph,
including Tools hidden from configuration pickers. API 32 adds actual Identity
Agent execution in owner-managed Sessions and
`host.identity_agents` for creating/configuring an Extension's own specialists.
The original `identity_profile` remains a temporary configuration snapshot.
For explicit membership pages, `await host.identity_agents.profiles(agent_ids)` returns up to 100 addressed profiles keyed by id, with their names, ownership, placement and persisted incarnation (null for an unstamped legacy profile). Missing ids are omitted. Only the creating Extension receives its original `creation_request_id` when one exists.
Owner-bound identity creation accepts a stable `request_id`; retrying the exact
owner, Agent id, request and configuration returns the original identity.

For optional support in shared code, `require_api(minimum=31)` returns the
running host's API version or raises; `maximum=` can bound a tested version
range. Use the manifest's `required_features` for load-time feature negotiation,
and a live `host.services.describe()` to discover available product services.
Do not infer the server API from the native Desktop version:
`vbot_extension_sdk.desktop.DESKTOP_EXTENSION_API_VERSION` is independently 2.

API 31 also makes service observers resilient: `subscribe(..., on_error=...)`
returns an `ExtensionSubscription`. Calling it remains compatible with the API
30 disposer; `.close()` is equivalent and `.status` exposes current state and
sanitized failure diagnostics. A callback error or timeout marks it degraded,
and later invalidations can recover it. Invalidation is a signal to read current
state, not an event log or an instruction to repeat a mutation.

## Operator input in owned Sessions

Require `"required_features": ["ui.writable-session-chats"]` for a page that
needs the [host composer](../../webui/extension-sdk/README.md). A normal embed
remains read-only. App chat profiles retain their own lifecycle.

Add a policy to your existing Session runtime. For example, an owner that keeps
one open participant in `self.current`, with no capacity limit, can use this
method and register it with `api.register_session_runtime(..., input_policy=self.input_policy)`.

```python
async def input_policy(self, binding, owner, action, input_id, run_id):
    if binding != self.current or owner.epoch != self.handle.epoch:
        return "revoke"
    if action == "admitted":
        self.active_run_id = run_id
    return "allow"
```

The host resolves the exact live root and registration. Check your own current
state on every call. `check` is read-only. For `reserve`, atomically reserve a
place for the input or return `defer` to leave it in the Queue. Return
`suspend` for a reversible pause and `revoke` when the binding is permanently
ineligible. `release` frees an unused reservation. `admitted` identifies the
committed Run before its first request. Make both operations idempotent and
return `"allow"` or `None`. Use `await host.temporary_agents.wake_inputs()`
when capacity returns. A group can also be woken by id.

Keep owner locks out of calls that start or drain work. Closing a group parks
pending inputs for reopening. For a permanent stop use
`await host.temporary_agents.close_group(group_id, withdraw_inputs=True)`.
Recover the Run for an accepted human input with
`await host.temporary_agents.owned_run_by_accessor_input(group_id, input_id)`.

For a draft, add `resolve_draft(page_id, target, draft_key, request_id)` to the
same registration. Validate the requesting page and owner-local target. On
the first send, create or reopen the participant and persist the exact mapping
before returning a dict with `group_id`, `participant_id`, `generation_id` and
optional owner-local navigation ids such as `topic_id`. Exact retries must return that generation. Reject reuse
for another target. No draft callback receives the user's text or Attachments.

Use `api.register_session_tool(..., explicit_grant=True)` when existing
participants must never inherit a new Tool. Include its name in
`TemporaryAgentConfig(..., private_tools=[...])` for every binding requiring
it. Fixed selections must also name it. Missing grants or denials block
admission. To omit both sources of Memory for an Identity Session set
`personal_memory_enabled=False` and `project_memory_enabled=False`.

Use `api.operations.register(..., operator_only=True)` for a private projection
or a user choice. The server requires a current operator request, including
manual CLI. Agent CLI, Service calls and in-process callers cannot invoke it.

## Services owned by an Extension

This complete entry registers a query and an observable resource. Install it in
an Extension directory with an API 31 manifest and reload that server's
Extensions. Its resource and service are `extension:<percent-encoded-directory-name>:entries`
and `extension:<percent-encoded-directory-name>:list`.

```python
from typing import Any
from vbot_extension_sdk import ExtensionAPI, ExtensionHost


def register(api: ExtensionAPI) -> None:
    api.register_resource("entries", description="Current entries")

    async def list_entries(params: dict[str, Any]) -> dict[str, Any]:
        return {"items": []}

    api.register_service(
        "list",
        kind="query",
        handler=list_entries,
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        resources=("entries",),
        description="List current entries",
    )

    async def start(host: ExtensionHost) -> None:
        assert host.services is not None
        host.services.publish("entries")

    api.operations.startup.append(start)
```

Publish after an owned state change with `host.services.publish("entries",
scope={...})`; a declared scope schema validates the scope. Consumers discover
the canonical service/resource ids through `describe()` and use `query`,
`execute` and `subscribe` on their owner-bound host. Pages additionally declare
their service allowlist. A disabled or reloaded owner retires its services,
subscriptions and old host; retain no old registration handles.

To keep each calling Extension's records separate, register each read and
write Service with `with_caller=True`. The host calls `handler(params, caller_name)`
with the registered name of the Extension whose host issued the call. Use that
name as the owner key. Fields in `params` cannot override it. The host rejects
calls without a current Extension registration. A page calling an allowed
Service uses its owning Extension's registration. The name identifies the
Extension only and conveys no human or operator authority. By default, handlers
continue to receive just `params`.

## Provider and Channel adapters

Import `ProviderAdapter` from `vbot_extension_sdk.providers`. A custom subclass
implements `send`, `stream`, `normalize_response` and `aclose`. The host calls
its constructor with four positional arguments: `ProviderConfig`, `TokenGetter`,
the Connection's optional base URL, and `AuthConfig`. It also passes keyword
arguments `model_lookup`, `debug_recorder`, `connection_mode` and `http_transport`;
accept them and forward the lookup/recorder to `super().__init__`.
`TokenGetter` is an async callable returning the current credential.
The host supplies an opaque HTTP pool scope. Call `http_transport.borrow()` for
the `httpx.AsyncBaseTransport` when creating an HTTP client and close that client
in `aclose`.
Normalize stream deltas and terminal
outcomes using the exported helpers. Register it with
`api.register_provider(definition, adapter_type=MyAdapter)`; omit `adapter_type`
to use an existing named wire adapter.

Import `ChannelAdapter`, `ChannelConfig`, `ChannelAdapterContext`,
`ConversationTransport`, `ConversationFacts` and `RouteFacts` from
`vbot_extension_sdk.channels`. The synchronous factory receives configuration
and the context, and constructs the adapter without I/O. `start()` connects,
reports `_report_connected()` and attaches its `ConversationTransport` to
`context.engine`; inbound messages go through `handle_inbound_text` or
`handle_inbound_media` so common authorization and routing remain active.
The engine's optional `inbox_claim` keyword is an opaque handle for a delivery
stored in the host's Channel inbox. Extension adapters omit it when submitting
their own inbound messages and replies.
`ensure_outbound_session()` delegates to `engine.ensure_channel_session()`.
Implement `send()` and `stop()`; mark uncertain delivery with `ChannelError`
and use `DeliveryProgress` for multipart writes. The public type declarations
include the full adapter and transport signatures and their data values.

## Build the distributable

From a vBot development checkout with its declared `hatchling` build dependency:

```bash
python -m pip wheel --no-deps --no-build-isolation ./sdk/python --wheel-dir ./resources/sdk
```

Publish/copy the resulting wheel, not this metadata-only build directory. The
runtime package's source is `vbot_extension_sdk/`; update its declarations and
rebuild the wheel together. `tests/core/extensions/test_python_sdk.py` checks
every exported declaration against its canonical owner: namespace inventory,
method and attribute annotations, aliases, async behavior, abstract and Protocol
implementation obligations, callable argument kinds, and defaults. Concrete
immutable defaults are recorded in the declarations and compared by value;
factory and opaque object defaults use `...`, whose presence and type are checked.
Declared `Any` positions intentionally permit more specific host types.

The two host-supplied constructors above are the only named shape exemptions.
PEP 695/Literal aliases are structurally compared separately because stubtest
does not understand all of their runtime representations. Internal extra members
are permitted, but new exported names and new required subclass methods cannot
silently escape the check. The package contract also type-checks an isolated
authoring consumer and compares every shipped SDK source/type file with the wheel.
