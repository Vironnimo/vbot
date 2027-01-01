"""Explicit application, configuration and operational service declarations.

Each entry has been checked against its canonical RPC owner. The companion
exclusions are a deliberate contract, not a wildcard fallback for new methods.
"""

from core.performance import (
    HISTORY_RETENTION_DAYS,
    MAX_ALLOCATION_SECONDS,
    MAX_HEAP_TOP,
    MAX_HISTORY_NAMES,
    MAX_HISTORY_WINDOWS,
    MAX_RECORDING_SECONDS,
)
from core.statistics import REPORT_SECTIONS
from core.statistics.statistics import MAX_RUN_ACTIVITY

from . import configuration, providers
from .common import (
    ServiceDefinition,
    array,
    boolean,
    enum,
    integer,
    nonempty,
    nullable,
    params,
    service,
    string,
)
from .conversation import PERMISSION_RULES

RPC_ONLY_FIELDS = {
    "files.list": {"ssh_directory": "Only the operator can select a draft SSH directory."},
    "live.status": {
        "conversation": "Only the Accessor can select a Chat Session for a Live call.",
    },
    **providers.RPC_ONLY_FIELDS,
    **configuration.RPC_ONLY_FIELDS,
    "statistics.report": {
        "usage_detail": "Accessors can load the recent calls on demand.",
        "sparse_usage_series": "Usage charts can fill empty intervals from the series bounds.",
    },
    "statistics.run_activity": {
        "include_revision": "Accessors can check the same selection across multiple pages.",
    },
}

_STRING = string()
_ID = nonempty()
_TIMESTAMP = {**string("ISO 8601 timestamp with an explicit UTC offset."), "format": "date-time"}

SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    service("activity.list", "query", params(), (), "Read current background activity."),
    service(
        "activity.dismiss",
        "execute",
        params({"id": _ID}, ("id",)),
        (),
        "Dismiss a finished background activity for all clients.",
    ),
    service("application.changelog", "query", params(), (), "Read bundled stable release notes."),
    service(
        "application.update_status",
        "query",
        params(),
        ("application",),
        "Read the installation's update availability.",
    ),
    service(
        "client.list",
        "query",
        params(),
        ("clients",),
        "List connected app clients and their presence.",
    ),
    service(
        "computers.list",
        "query",
        params(),
        ("computers",),
        "Discover registered Computers and their public capabilities.",
    ),
    *providers.SERVICE_DEFINITIONS,
    *configuration.SERVICE_DEFINITIONS,
    service(
        "permissions.validate",
        "query",
        params(
            {
                "permission_rules": {
                    "description": (
                        "Candidate Permission Rules or null. Invalid candidates are accepted "
                        "intentionally: the result contains all editor diagnostics. "
                        "x-candidate-schema describes the valid shape."
                    ),
                    "x-candidate-schema": nullable(PERMISSION_RULES),
                },
                "agent_id": _ID,
                "new_agent": boolean(),
                "cron_job": boolean(
                    "With agent_id: the rules of a Cron job, which apply over that Agent's "
                    "effective rules."
                ),
            },
            ("permission_rules",),
        ),
        ("settings", "agents"),
        (
            "Validate and preview Permission Rules without saving or granting "
            "access; semantic errors are returned as editor diagnostics."
        ),
    ),
    service(
        "permissions.session",
        "query",
        params(
            {
                "agent_id": _ID,
                "session_id": _ID,
                "working_project_id": nullable(_ID),
                "profile": _ID,
            },
            ("agent_id",),
        ),
        ("sessions", "agents", "settings"),
        "Describe a Session's effective rules, inherited ceilings and stored grants.",
    ),
    service(
        "permissions.pending",
        "query",
        params(),
        (),
        "Read pending Tool approval requests; only the authenticated operator may answer them.",
    ),
    service(
        "statistics.report",
        "query",
        params(
            {
                "since": nullable(_TIMESTAMP),
                "until": nullable(_TIMESTAMP),
                "timezone": nullable(string("IANA timezone name.")),
                "sections": nullable({**array(enum(*REPORT_SECTIONS)), "minItems": 1}),
                "period": boolean(),
            }
        ),
        ("statistics",),
        (
            "Read selected Statistics report sections in a time window or the shared "
            "measurement period."
        ),
    ),
    service(
        "statistics.period",
        "query",
        params(),
        ("statistics",),
        "Read the shared measurement period.",
    ),
    service(
        "statistics.period.start",
        "execute",
        params(),
        ("statistics",),
        "Start a new shared measurement period without changing recorded usage.",
    ),
    service(
        "statistics.period.clear",
        "execute",
        params(),
        ("statistics",),
        "Clear the shared measurement start without deleting usage.",
    ),
    service(
        "statistics.run_activity",
        "query",
        params(
            {
                "since": _TIMESTAMP,
                "until": _TIMESTAMP,
                "limit": integer(1, MAX_RUN_ACTIVITY),
                "offset": integer(0, 2**63 - 1),
            },
            ("since", "until"),
        ),
        ("statistics",),
        "Read bounded Run activity overlapping a required time window.",
    ),
    service(
        "statistics.session_usage",
        "query",
        {
            **params(
                {
                    "agent_id": _ID,
                    "session_id": _ID,
                    "session_ids": {**array(_ID), "minItems": 1, "maxItems": 20},
                }
            ),
            "oneOf": [
                {"required": ["session_id"], "not": {"required": ["session_ids"]}},
                {"required": ["session_ids"], "not": {"required": ["session_id"]}},
            ],
        },
        ("statistics",),
        "Read a Session tree's usage, or select up to twenty Session trees by id.",
    ),
    *providers.TASK_MODEL_SERVICES,
    service(
        "speech.local_memory_status",
        "query",
        params(),
        (),
        "Read loaded local Speech Models and memory use.",
    ),
    service(
        "speech.local_unload",
        "execute",
        params({"target": _ID}, ("target",)),
        (),
        "Unload one local Speech Model.",
    ),
    service(
        "speech.prepare_transcription",
        "execute",
        params(),
        (),
        "Prepare the bound local speech-to-text Model for an upcoming transcription.",
    ),
    service(
        "recall.status", "query", params(), (), "Read semantic Recall indexing status and coverage."
    ),
    service(
        "recall.rebuild_index",
        "execute",
        params(),
        (),
        "Rebuild the current embedding-space index from canonical passages.",
    ),
    service(
        "live.status",
        "query",
        params(),
        ("settings",),
        "Read live voice binding readiness without starting an Accessor media session.",
    ),
    service(
        "filesystem.list",
        "query",
        params(
            {
                "path": nullable(_STRING),
                "root": _ID,
                "include_files": boolean(),
                "prefix": nullable(_STRING),
            }
        ),
        (),
        "List a server directory or root locations; root confines relative traversal.",
    ),
    service(
        "filesystem.create_directory",
        "execute",
        params({"path": _STRING, "name": _ID, "root": _ID}, ("path", "name")),
        (),
        "Create one directory without modifying an existing entry.",
    ),
    service(
        "filesystem.create_file",
        "execute",
        params({"path": _STRING, "name": _ID, "root": _ID}, ("path", "name")),
        (),
        "Create one empty file without modifying an existing entry.",
    ),
    service(
        "files.list",
        "query",
        params(
            {
                "agent_id": _ID,
                "session_id": _ID,
                "working_project_id": nullable(_ID),
                "directory": nullable(_STRING),
            },
            ("agent_id",),
        ),
        (),
        "Read file-mention candidates for an Agent's Session or draft Working Project.",
    ),
    *configuration.PROMPT_SERVICES,
    service(
        "terminal.list",
        "query",
        params(),
        ("terminals",),
        "Read Terminal Sessions, groups and launch history.",
    ),
    service(
        "terminal.programs",
        "query",
        params(),
        ("terminals",),
        "Read running programs of Terminal Sessions.",
    ),
    service(
        "terminal.read",
        "query",
        params({"terminal_id": _ID}, ("terminal_id",)),
        ("terminals",),
        "Read a Terminal Session's bounded screen snapshot.",
    ),
    service(
        "terminal.group.create",
        "execute",
        params({"name": _ID}, ("name",)),
        ("terminals",),
        "Create a Terminal group.",
    ),
    service(
        "terminal.group.rename",
        "execute",
        params({"group_id": _ID, "name": _ID}, ("group_id", "name")),
        ("terminals",),
        "Rename a Terminal group.",
    ),
    service(
        "terminal.group.delete",
        "execute",
        params({"group_id": _ID}, ("group_id",)),
        ("terminals",),
        "Delete a Terminal group, preserving its Terminal Sessions.",
    ),
    service(
        "terminal.group.order",
        "execute",
        params({"group_id": _ID, "order": array(_ID)}, ("group_id", "order")),
        ("terminals",),
        "Set the order of Terminal Sessions in a group.",
    ),
    service(
        "terminal.move",
        "execute",
        params({"terminal_id": _ID, "group_id": nullable(_ID)}, ("terminal_id", "group_id")),
        ("terminals",),
        "Move a Terminal Session into a group or unpin it with null.",
    ),
    service(
        "terminal.kill",
        "execute",
        params({"terminal_id": _ID}, ("terminal_id",)),
        ("terminals",),
        "Terminate a Terminal Session through its owner.",
    ),
    service(
        "terminal.forget",
        "execute",
        params({"terminal_id": _ID}, ("terminal_id",)),
        ("terminals",),
        "Forget a completed Terminal Session.",
    ),
    service(
        "portal.close",
        "execute",
        params({"id": _ID}, ("id",)),
        ("portals",),
        "Close an existing Portal without issuing a browser access capability.",
    ),
    service("log.list", "query", params(), (), "List available application log files."),
    service(
        "log.read",
        "query",
        params({"file": _ID, "before": integer(1), "cursor": _ID}, ("file",)),
        (),
        "Read a bounded page from an application log.",
    ),
    service(
        "debug.status",
        "query",
        params(),
        ("settings", "debug_traces"),
        "Read diagnostic recording state.",
    ),
    service(
        "debug.trace_list",
        "query",
        params(),
        ("debug_traces",),
        "List sanitized Model trace metadata when debug mode is enabled.",
    ),
    service(
        "debug.trace_get",
        "query",
        params({"trace_id": _ID}, ("trace_id",)),
        ("debug_traces",),
        "Read one sanitized Model trace when debug mode is enabled.",
    ),
    service(
        "debug.trace_clear", "execute", params(), ("debug_traces",), "Delete retained Model traces."
    ),
    service(
        "debug.speech_clear",
        "execute",
        params(),
        ("debug_traces",),
        "Delete retained Speech recordings.",
    ),
    service(
        "debug.model_probe",
        "execute",
        params({"provider_id": _ID, "connection_id": _ID}, ("provider_id", "connection_id")),
        ("debug_traces",),
        (
            "Probe a Connection's catalog endpoint and record a sanitized diagnostic "
            "trace when debug is enabled."
        ),
    ),
    service(
        "performance.snapshot",
        "query",
        params(),
        (),
        "Read runtime performance gauges, histograms and Event Loop stalls.",
    ),
    service(
        "performance.history",
        "query",
        params(
            {
                "since": _TIMESTAMP,
                "until": _TIMESTAMP,
                "limit": integer(1, MAX_HISTORY_WINDOWS),
                "names": {**array(_ID), "maxItems": MAX_HISTORY_NAMES},
            }
        ),
        (),
        "Read bounded retained performance summaries.",
    ),
    service(
        "performance.report",
        "query",
        params({"hours": integer(1, HISTORY_RETENTION_DAYS * 24), "compare": _ID}),
        (),
        "Rank what stands out in the performance history and compare it with an earlier "
        "period or build.",
    ),
    service(
        "performance.evidence",
        "query",
        params({"evidence_id": _ID}),
        (),
        "List the diagnoses the server saved on RAM jumps and long stalls, or read one.",
    ),
    service(
        "performance.memory",
        "query",
        params(),
        (),
        "Measure private RAM by server process group.",
    ),
    service(
        "performance.allocations_start",
        "execute",
        params({"max_seconds": integer(1, MAX_ALLOCATION_SECONDS)}),
        (),
        "Sample server RAM growth and Python code activity for a bounded interval.",
    ),
    service(
        "performance.allocations_stop",
        "execute",
        params(),
        (),
        "Finish sampling memory growth or read the result after automatic stop.",
    ),
    service(
        "performance.heap",
        "query",
        params({"top": integer(1, MAX_HEAP_TOP)}),
        (),
        "Read a bounded heap type census, without object contents.",
    ),
    service(
        "performance.recording_list",
        "query",
        params({"limit": integer(1, 100)}),
        (),
        "List retained performance recordings.",
    ),
    service(
        "performance.recording_start",
        "execute",
        params({"label": _ID, "max_seconds": integer(1, MAX_RECORDING_SECONDS)}),
        (),
        "Start the shared bounded performance recording.",
    ),
    service(
        "performance.recording_stop",
        "execute",
        params(),
        (),
        "Stop and persist the shared performance recording.",
    ),
    service(
        "data_store.status",
        "query",
        params({"verify_search": boolean(), "notices_only": boolean()}),
        ("data_store",),
        "Read canonical database and snapshot health, optionally checking the search projection.",
    ),
    service(
        "data_store.snapshot_create",
        "execute",
        params({"reason": enum("manual", "rpc", "update", "recovery")}),
        ("data_store",),
        "Create a consistent data snapshot through the shared snapshot barrier.",
    ),
    service(
        "data_store.incident_acknowledge",
        "execute",
        params({"incident_id": _ID}, ("incident_id",)),
        ("data_store",),
        "Acknowledge a diagnosed recovery incident.",
    ),
    service(
        "data_store.unregister",
        "execute",
        params({"name": _ID}, ("name",)),
        ("data_store",),
        "Unregister an inactive Extension database with canonical retirement safeguards.",
    ),
    service(
        "managed_service.get",
        "query",
        params({"id": enum("searxng")}, ("id",)),
        (),
        "Read the installation-owned search service's state and available actions.",
    ),
    service(
        "managed_service.apply",
        "execute",
        params(
            {
                "id": enum("searxng"),
                "action": _ID,
                "plan_id": nullable(_STRING),
                "allow_prerequisites": boolean(),
            },
            ("id", "action"),
        ),
        (),
        (
            "Apply an action advertised by managed_service.get, preserving "
            "installation plan admission and Settings conflict checks."
        ),
    ),
    service(
        "setup.get",
        "query",
        params(),
        ("setup",),
        "Read shared first-setup progress, observing completed configuration.",
    ),
    service(
        "setup.update",
        "execute",
        params({"step": enum("provider", "model", "components", "services")}, ("step",)),
        ("setup",),
        "Record the current first-setup step.",
    ),
    service("setup.finish", "execute", params(), ("setup",), "Mark shared first setup complete."),
    service(
        "extensions.list",
        "query",
        params(),
        ("extensions",),
        "Discover Extension state, public configuration and capability diagnostics.",
    ),
    service(
        "extensions.reload",
        "execute",
        params(),
        ("extensions", "skills", "commands"),
        (
            "Reload the Extension layer; a successfully committed mutation keeps its "
            "result even if this owner retires."
        ),
    ),
)

SERVICE_EXCLUSIONS = {
    "auth.login_ticket": (
        "Issues an authentication capability for a signed-in Device; requires "
        "that request's principal."
    ),
    "devices.list": "Device administration requires a signed-in request principal.",
    "devices.android_setup": "Android setup requires a signed-in request principal.",
    "devices.rename": "Device administration requires a signed-in request principal.",
    "devices.revoke": "Revoking a Device requires a signed-in request principal.",
    "devices.revoke_others": "The identity of the Device to keep comes from the signed-in request.",
    "devices.logout": "Logs out the calling Device; an Extension has no Device identity.",
    "devices.pending": "Pairing inspection requires a signed-in request principal.",
    "devices.approve": "Pairing approval is an authenticated operator decision.",
    "devices.deny": "Pairing denial is an authenticated operator decision.",
    "computers.remove": "Computer trust removal requires an authenticated operator principal.",
    "computers.phone_agents": "Phone access grants are visible only to signed-in operators.",
    "computers.set_phone_agent": "Only signed-in operators can change phone access grants.",
    "computers.check_ssh_directory": "Only the operator can select an SSH destination to check.",
    "application.update_continuation": (
        "Private installation control protocol, authorized by a control token "
        "and durable handoff ticket."
    ),
    "application.update_handoff_mint": (
        "Private update handoff bound to a live Bash Tool-call token."
    ),
    **providers.SERVICE_EXCLUSIONS,
    "secrets.list": (
        "Global credential-store administration is separate from public product Services."
    ),
    "secrets.set": "Writes global environment credentials; use the operator credential surface.",
    "secrets.unset": "Removes global environment credentials; use the operator credential surface.",
    "agent_secrets.list": (
        "Agent Secret management includes operator-owned grants and pending "
        "requests, separate from integration data."
    ),
    "agent_secrets.create": "Creates an operator-owned Secret and its Agent access policy.",
    "agent_secrets.update": "Changes an operator-owned Secret or its Agent access policy.",
    "agent_secrets.delete": "Deletes an operator-owned Secret and its grants.",
    "agent_secrets.reveal": "Reveals Secret material to the operator.",
    "agent_secrets.answer": "Answers a human Secret request and grants the requesting Run access.",
    "agent_secrets.give": "Grants Secret material to an Agent as a human decision.",
    "agent_secrets.decline": "Resolves an operator's pending Secret request.",
    "agent_secrets.source_entries": "Browses an operator-owned credential source.",
    "agent_secrets.source_lock": "Controls an operator-owned credential source's locked state.",
    "agent_secrets.source_unlock": "Unlocks an operator-owned credential source with secret input.",
    **configuration.SERVICE_EXCLUSIONS,
    "permissions.resolve": "Tool approval resolution represents a human consent decision.",
    "skill.install_cli": "Private remote Skill install bound to one live shell call.",
    "permissions.review_cli": "Private CLI authorization bound to one live shell call.",
    "permissions.set_session_rules": (
        "Widening or replacing a Session's rules requires an authenticated operator principal."
    ),
    "permissions.set_session_approvals": (
        "Choosing whether a Session asks for approval requires an authenticated operator principal."
    ),
    "permissions.remove_session_grants": (
        "Editing a user's Session Grants requires an authenticated operator principal."
    ),
    "permissions.profiles": "The profile picker and its rules are served through operator RPCs.",
    "permissions.save_profile": "Only the operator can define or change Agent permission profiles.",
    "permissions.delete_profile": "Only the operator can delete Agent permission profiles.",
    "permissions.clear_session_ceiling": (
        "Lifting inherited limits requires an authenticated operator principal."
    ),
    "file.preview_open": (
        "Mints a browser file-delivery capability bound to the requesting principal."
    ),
    "file.preview_revision": (
        "Consumes a browser file-delivery capability; not a transport-independent file API."
    ),
    "portal.list": (
        "Includes browser Portal capabilities bound to the requesting principal; "
        "portal.close remains public."
    ),
    "terminal.start": (
        "Launches an operator Terminal with operator execution authority; "
        "Extension execution uses its declared capabilities."
    ),
    "terminal.input": (
        "Injects operator input into a Terminal; exposing it would falsely "
        "attribute an Extension action to the operator."
    ),
    "live.start": (
        "Starts an Accessor-owned media session whose stream requires a live owner socket."
    ),
    "live.focus": "Changes the Chat Session addressed by an Accessor-owned Live call.",
    "live.stop": "Controls an Accessor-owned media session; use its owner transport.",
    "voice.wakeword_command": "Dispatches a spoken Desktop wakeword command on the user's behalf.",
    "voice.wakeword_routing": "Controls a Desktop's wakeword destinations for an Accessor.",
    "live.ui_result": (
        "Answers a specific Accessor's live UI request and must remain bound to that owner."
    ),
    "speech.local_setup_restart": (
        "Restarts the server as the operator's installation follow-up; not a product data mutation."
    ),
    "performance.client_report": (
        "Accepts measurements attributed specifically to the WebUI transport; "
        "Extensions must not impersonate it."
    ),
    "debug.speech_list": (
        "Returns authenticated audio-delivery URLs tied to the HTTP Accessor, "
        "not portable recording data."
    ),
    "extensions.set_secret": (
        "Writes an Extension's declared secret through the operator credential surface."
    ),
    "extensions.operation": (
        "Legacy management-operation transport; cross-Extension calls use "
        "explicitly exported Services."
    ),
    "extensions.contribution_operation": (
        "UI contribution dispatch is bound to its registration epoch and "
        "declared operations; cross-Extension calls use Services."
    ),
    "extensions.contribution_sources": (
        "Batched browser source reads are registration-bound presentation transport; "
        "cross-Extension calls use explicitly exported Services."
    ),
    "extensions.contributions": (
        "Projects browser Pages with principal-bound asset capabilities; query "
        "declared Services for portable data."
    ),
    "extensions.pages": "Projects browser Pages with principal-bound asset capabilities.",
    "extensions.requests": (
        "Extension interaction requests belong to the management/interaction transport."
    ),
    "extensions.page_service": (
        "Page-to-Service bridge checks that Page's registration and allowlist; "
        "backend Extensions call Services directly."
    ),
    "extensions.page_run": (
        "Page-owned temporary Run projection belongs to its registration-bound browser bridge."
    ),
    "extensions.page_history": (
        "Page-owned temporary Session history belongs to its registration-bound browser bridge."
    ),
    "extensions.page_session": "The registered page resolves only its own participant Sessions.",
    "extensions.page_session_draft": "A host composer prepares a page's declared user chat target.",
    "extensions.page_open_specialist": "Starts a chat with the current page's registered profile.",
    "extensions.page_tool_call": (
        "Page-owned Tool-call projection belongs to its registration-bound browser bridge."
    ),
    "extensions.page_timeline_children": (
        "Page-owned timeline projection belongs to its registration-bound browser bridge."
    ),
    "extensions.page_cancel_tool": (
        "Page-owned Tool cancellation belongs to its registration-bound browser bridge."
    ),
}
