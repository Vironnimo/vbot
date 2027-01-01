"""Shared CLI target arguments, value readers, and help vocabulary."""

from __future__ import annotations

import argparse
import json
import math
from typing import TYPE_CHECKING, Any, override

from core.channels import (
    ALLOWED_CHANNEL_DM_SCOPES,
    ALLOWED_CHANNEL_PLATFORMS,
    ALLOWED_CHANNEL_RESPONSE_MODES,
)
from core.model_tasks import SUPPORTED_TASK_TYPES
from core.models import MODEL_TASK_ORDER
from core.providers.reasoning import THINKING_EFFORT_ORDER
from core.utils.config import DEFAULT_HOST, DEFAULT_PORT

if TYPE_CHECKING:
    from core.permissions import PresetName

# Public paths are registered here, alongside their compatibility spellings.
# Dispatch keeps its existing action ids; help teaches the readable paths.
COMMAND_PATHS: dict[str, dict[str, tuple[str, ...]]] = {
    "project": {
        "set-override": ("override", "set"),
        "clear-override": ("override", "clear"),
        "rm": ("remove",),
    },
    "session": {
        "set-compaction-policy": ("policy", "set"),
        "link-channel": ("channel", "link"),
        "permissions-show": ("permissions", "show"),
        "permissions-set": ("permissions", "set"),
        "permissions-revoke": ("permissions", "revoke"),
    },
    "channel": {
        "set-token": ("token", "set"),
        "telegram-setup": ("telegram", "setup"),
        "telegram-rotate": ("telegram", "rotate"),
        "telegram-status": ("telegram", "status"),
        "telegram-cancel": ("telegram", "cancel"),
        "telegram-reset": ("telegram", "reset"),
        "telegram-relink": ("telegram", "relink"),
        "telegram-invite": ("telegram", "invite"),
        "telegram-revoke": ("telegram", "revoke"),
        "telegram-token": ("telegram", "token"),
        "telegram-confirm": ("telegram", "confirm"),
        "telegram-create": ("telegram", "create"),
        "telegram-chats": ("telegram", "chats"),
        "whatsapp-setup": ("whatsapp", "setup"),
        "whatsapp-status": ("whatsapp", "status"),
        "whatsapp-pair": ("whatsapp", "pair"),
        "whatsapp-account": ("whatsapp", "account"),
        "grant-admin": ("admin", "grant"),
        "revoke-admin": ("admin", "revoke"),
        "set-member-tools": ("member-tools", "set"),
    },
    "prompt": {"set-layout": ("layout", "set"), "reset-layout": ("layout", "reset")},
    "provider": {
        "set-key": ("key", "set"),
        "unset-key": ("key", "unset"),
        "connect-status": ("connection", "status"),
        "usage-history": ("history", "list"),
        "usage-history-clear": ("history", "clear"),
        "custom-list": ("custom", "list"),
        "custom-save": ("custom", "save"),
        "custom-show": ("custom", "show"),
        "custom-delete": ("custom", "delete"),
    },
    "model": {
        "favorite-list": ("favorite", "list"),
        "favorite-add": ("favorite", "add"),
        "favorite-remove": ("favorite", "remove"),
    },
    "task-model": {
        **{
            f"local-{verb}": ("local", verb)
            for verb in ("status", "install", "cancel", "memory", "unload")
        },
        "set-option": ("option", "set"),
        "unset-option": ("option", "unset"),
        "options": ("option", "list"),
        "targets": ("target", "list"),
    },
    "skill": {"write-file": ("file", "write"), "remove-file": ("file", "remove")},
    "performance": {
        "record-start": ("record", "start"),
        "record-stop": ("record", "stop"),
        "allocations-start": ("allocations", "start"),
        "allocations-stop": ("allocations", "stop"),
    },
    "statistics": {
        "period-show": ("period", "show"),
        "period-start": ("period", "start"),
        "period-clear": ("period", "clear"),
    },
    "debug": {
        "speech-list": ("speech", "list"),
        "speech-show": ("speech", "show"),
        "speech-clear": ("speech", "clear"),
    },
}

SERVER_COMMANDS = ("start", "stop", "restart", "status")


# The canonical effort ladder; an unset effort inherits the next default.
THINKING_EFFORTS = THINKING_EFFORT_ORDER


# Argparse choices need a deterministic order; the canonical sets are unordered.
CHANNEL_PLATFORMS = tuple(sorted(ALLOWED_CHANNEL_PLATFORMS))


CHANNEL_DM_SCOPES = tuple(sorted(ALLOWED_CHANNEL_DM_SCOPES))


CHANNEL_RESPONSE_MODES = tuple(sorted(ALLOWED_CHANNEL_RESPONSE_MODES))


CRON_STATUSES = ("active", "paused")
CRON_DELIVERY_KINDS = ("app", "chat", "none")


STATISTICS_SECTIONS = (
    "overview",
    "activity",
    "extensions",
    "usage",
    "runs",
    "compactions",
    "errors",
    "failures",
    "tools",
    "skills",
)


TASK_TYPES = tuple(sorted(SUPPORTED_TASK_TYPES))


MODEL_TASK_TYPES = tuple(MODEL_TASK_ORDER)


# Mirrors core.secrets SECRET_KINDS and SINK_CLASSES (guarded by a test): importing
# core.secrets would load the Secret Store and the database kernel for every help call.
AGENT_SECRET_KINDS = ("token", "login", "text")
AGENT_SECRET_SINKS = ("environment", "terminal", "files", "typing", "external_tools")


AREA_HELP = {
    "activity": "List background Model installations, WhatsApp setup and Recall indexing",
    "recall": "Show semantic Recall index coverage, the embedding Model and any indexing error",
    "setup": "Open guided setup, show its saved status, or finish it with current settings",
    "service": "Manage optional services installed by vBot",
    "external": "Read external Sessions and Memories or import them into vBot",
    "server": "Start, stop, restart, and inspect the local server",
    "desktop": "Open the desktop window pointed at a local or remote server",
    "wakeword": "Inspect or change the Agent and Session for a Desktop's wakeword commands",
    "home": "Show the application and data directories",
    "update": "Update this installation, inspect or resume updates, and activate prepared versions",
    "rollback": "Return to the previous installation, keeping current data",
    "application": "Manage the packaged local vBot application",
    "uninstall": "Remove the application, its data, or both with explicit confirmation",
    "autostart": "Enable, disable, or inspect starting this installation at logon or boot",
    "agent": "Inspect and manage agent configs",
    "project": "Inspect and manage projects and their scanned teams",
    "session": "Inspect and manage agent chat sessions",
    "archive": "List, inspect, restore and permanently delete archived Agents, Projects "
    "and Sessions",
    "chat": "Send one message to an Agent Session and print the answer",
    "tui": "Open the interactive full-screen terminal chat",
    "data-store": (
        "Inspect, snapshot, verify, recover, and release the canonical SQLite databases, "
        "restore configuration backups, and manage the Secret Store"
    ),
    "agent-secrets": (
        "Manage Agent Secrets, the passwords and keys Agents use by reference without "
        "seeing them, their requests and the Secret Sources they come from"
    ),
    "channel": "Inspect and manage channel configs",
    "tool": "Inspect public tool catalog",
    "prompt": "Inspect and manage System Prompt blocks",
    "log": "Inspect parsed server logs",
    "provider": "Inspect and configure provider connections",
    "model": "Inspect and refresh model catalogs",
    "task-model": "Inspect and manage specialized task-model bindings",
    "skill": "Inspect and manage skills, including the disable/share policy",
    "memory": "Inspect and manage pinned Memory for an Identity Agent or Project",
    "librarian": "Inspect, start and undo Librarian passes that curate your agents' skills",
    "extensions": "Inspect and toggle loaded extensions",
    "automation": "Manage scheduled and event-triggered Agent Runs",
    "devices": "List, approve, rename and revoke the devices that may sign in to the server",
    "approvals": "Inspect and answer waiting Tool permission requests",
    "permission-profiles": "Manage named Agent permission profiles",
    "statistics": "Inspect usage statistics computed from persisted sessions",
    "config": "Inspect and update public Settings paths",
    "debug": "Inspect debug mode state and stored traces",
    "performance": "Inspect server performance metrics and record Perfetto timelines",
    "doctor": "Run local configuration health checks and write recovery reports",
}


SERVER_HELP = {
    "start": "Start the local vBot server",
    "stop": "Stop the local vBot server",
    "restart": "Restart the local vBot server",
    "status": "Show local server status",
}


AGENT_HELP = {
    "list": "List configured agents",
    "show": "Show one agent config",
    "create": "Create an agent config",
    "update": "Update an agent config",
    "rename": "Change an Identity Agent id and retarget live references",
    "reorder": "Set the Identity Agent roster order",
    "delete": "Archive an Identity Agent with its Sessions, or delete it permanently",
}


PROJECT_HELP = {
    "add": "Add a project from a repo directory and show its scan preview",
    "list": "List configured projects",
    "reorder": "Set the Project list order",
    "show": "Show one project's config, team, and scan report",
    "set": "Update one project's config",
    "set-override": "Set one project-team agent override",
    "clear-override": "Clear one project-team agent override",
    "rm": "Remove a project, archiving its anchor and Sessions, or delete them permanently",
    "detect": "Detect source formats and context files in a directory",
}


SESSION_HELP = {
    "list": "List Sessions across Agents, newest activity first (read-only)",
    "wait": "Wait for one existing Run and read its result (read-only)",
    "show": "Read a Session transcript; --summary gives compact activity (read-only)",
    "usage": "Read tokens and USD costs for selected Session ids (read-only)",
    "create": "Create a new chat session for one agent",
    "delete": "Archive one agent's chat session, or delete it permanently",
    "fork": "Fork a session, optionally to another agent",
    "rename": "Set or clear a session's display title",
    "set-compaction-policy": "Set or clear a Session Policy override",
    "link-channel": "Link a session to a channel conversation for outbound replies",
}


ARCHIVE_HELP = {
    "list": "List archived Agents, Projects, Sessions and Extension groups",
    "show": "Show one archive entry's Sessions, files and restore check",
    "restore": "Restore an archive entry, optionally under a new id",
    "purge": "Delete archive entries permanently",
}


PERMANENT_DELETE_HELP = "Delete now instead of archiving; cannot be undone (requires --yes)"


DATA_STORE_HELP = {
    "status": "Show database health, data snapshots, configuration backups, and recovery incidents",
    "compact": "Reclaim disk space and enable ongoing space reclamation for the Session database",
    "snapshot": "Manage verified data snapshots of every canonical database",
    "config-backup": (
        "List, inspect and restore the automatic backups of the configuration files "
        "(settings, Agents, Projects, Channels, jobs, Secret Store, SOUL/USER/MEMORY.md, "
        "prompt overrides)"
    ),
    "incident": "Manage durable database recovery incidents",
    "unregister": "Release the database of a removed Extension (files move to quarantine)",
    "convert": (
        "Convert the documents an older vBot wrote to the current format (the updater does "
        "this on its own; for data directories it does not update)"
    ),
    "secrets": (
        "List, set and unset the credentials vBot itself uses in the encrypted Secret "
        "Store, or inspect, convert or replace the store. Values Agents use by reference "
        "are Agent Secrets: vbot agent-secrets"
    ),
}


AGENT_SECRETS_HELP = {
    "list": (
        "List the Agent Secrets with kind, lifetime, granted Agents, allowed uses and "
        "source state, and the Secret requests waiting for the user; never a concealed value"
    ),
    "add": (
        "Store a new Agent Secret; its value comes from a hidden prompt or from stdin, "
        "never from the command line"
    ),
    "update": "Change an Agent Secret's granted Agents, allowed uses, description, expiry or value",
    "delete": "Delete an Agent Secret; its stored value cannot be restored",
    "reveal": "Print the value of one field of an Agent Secret for the user",
    "answer": "Answer a waiting Secret request with its value from a hidden prompt or stdin",
    "decline": "Decline a waiting Secret request; the Agent continues without the Secret",
    "source": (
        "List, unlock and lock the Secret Sources (password managers) that Extensions "
        "provide, and list their entries"
    ),
}


AGENT_SECRETS_SOURCE_HELP = {
    "list": "List the Secret Sources with their state and the fields that unlock them",
    "unlock": "Unlock a Secret Source; its unlock fields come from hidden prompts or from stdin",
    "lock": "Lock a Secret Source",
    "entries": (
        "List the entries of a Secret Source with their visible fields; never a concealed value"
    ),
}


DATA_STORE_SECRETS_HELP = {
    "list": (
        "List the stored credential names with their state and where each value comes "
        "from; never a value"
    ),
    "set": (
        "Store a credential under <NAME>; the value is read from a hidden prompt or from "
        "stdin, never from the command line"
    ),
    "unset": "Remove the stored credential <NAME>; a process-environment value stays",
    "status": "Show the Secret Store's state and ignored plaintext credential files",
    "convert": (
        "Import the plaintext .env and OAuth token files into the Secret Store, then delete them"
    ),
    "reset": (
        "Replace a Secret Store whose key is lost with a new empty one (the old one moves "
        "to quarantine)"
    ),
}


DATA_STORE_CONFIG_BACKUP_HELP = {
    "list": "Compare each configuration backup with the next older readable backup",
    "show": "Show one configuration backup's files compared with the current ones",
    "restore": (
        "Restore named files, or every file, of one configuration backup; the state it "
        "replaces is backed up first. Restoring that backup does not delete newly created files"
    ),
}


DATA_STORE_SNAPSHOT_HELP = {
    "list": "List verified data snapshots",
    "create": "Create a verified data snapshot through the running server",
    "verify": "Verify every database and JSON document in one data snapshot",
    "restore": "Restore databases or JSON documents from one verified data snapshot",
}


CHANNEL_HELP = {
    "add": "Create a channel config",
    "list": "List channel configs",
    "settings": "Read named non-secret platform settings for one Channel",
    "remove": "Delete a channel config",
    "update": "Update a channel config",
    "enable": "Enable a channel listener",
    "disable": "Disable a channel listener",
    "status": "Show one channel listener status",
    "set-token": "Set or rotate a channel bot token from stdin",
    "identity": "Show or set the Channel account's own platform identity",
    "access": "List the Channel's saved groups or show participants and roles in one group",
    "grant-admin": "Grant one user admin access in one group",
    "revoke-admin": "Revoke one user's additional admin access in one group",
}


PROMPT_HELP = {
    "list": "List System Prompt blocks",
    "update": "Replace one editable prompt block's text",
    "reset": "Reset one editable prompt block to its inherited default",
    "create": "Create a custom user prompt block",
    "remove": "Remove a custom user prompt block",
    "set-layout": "Replace a scope's prompt block order and enabled states",
    "reset-layout": "Reset a scope's prompt layout to the bundled default",
    "preview": "Render one agent's complete system prompt",
}


LOG_HELP = {
    "list": "List available daily log files",
    "read": "Read parsed entries from one daily log file",
}


PROVIDER_HELP = {
    "list": "List provider connections and usability",
    "status": "Show one provider or connection status",
    "usage": "Show live Provider subscription usage and reset windows",
    "usage-history": "Show recorded Provider usage-limit observations",
    "usage-history-clear": "Delete all recorded Provider usage-limit observations",
    "set-key": "Set an API-key provider credential",
    "unset-key": "Remove an API-key provider credential",
    "enable": "Enable a provider connection (local providers start disabled)",
    "disable": "Disable a provider connection (no probes, no listed models)",
    "connect": "Connect a provider through OAuth or its program's own login",
    "disconnect": "Disconnect a provider in vBot; external program logins are unchanged",
    "connect-status": "Check Provider login, its known expiry, and any pending device flow",
    "custom-list": "List Settings-owned Custom Providers",
    "custom-save": "Create or replace a Custom Provider",
    "custom-delete": "Delete a Custom Provider",
}


MODEL_HELP = {
    "list": "List usable Models, filtered by name, Provider, task or capability",
    "show": "Show complete data for one Model",
    "refresh": "Refresh model catalogs",
    "forget-wire-facts": "Forget what live traffic taught about a Provider's or Model's wire",
}


TASK_MODEL_HELP = {
    "list": "List configured task-model bindings",
    "status": "Show whether one task type is configured and usable",
    "targets": "List available targets for one task type",
    "options": "Show supported, configured, and effective options for one task target",
    "set": "Bind one task type to a target and optionally set options",
    "set-option": "Set one option on the currently bound task target",
    "unset-option": "Remove one option from the currently bound task target",
    "clear": "Remove one task-type binding",
}


CRON_HELP = {
    "list": "List Automations",
    "create": "Create an Automation for one agent",
    "update": "Update an Automation",
    "delete": "Delete an Automation",
    "enable": "Enable an Automation",
    "disable": "Disable an Automation",
    "secret": "Show or rotate the secret for a webhook event or a task from a program",
}


DEVICES_HELP = {
    "pending": "Show the device requesting this pairing code without approving or denying it",
    "list": "List the paired devices with their last use",
    "approve": "Approve the device that shows this pairing code",
    "deny": "Refuse the device that shows this pairing code",
    "rename": "Rename a paired device",
    "revoke": "Revoke a device: it is signed out at once",
    "pair": (
        "Sign this computer's CLI in to a server that requires login: show a code to "
        "approve, then store the Device token"
    ),
    "logout": "Sign this computer's CLI out of a server: revoke its Device and delete the token",
}


STATISTICS_HELP = {
    "activity": "Show active days, streaks, and user-initiated Runs",
    "extensions": "Show activity and usage by Extension",
    "overview": "Show cost, tokens, cache, Run outcomes, leaders, and insights",
    "usage": (
        "Show cost and tokens by Model, Provider, Agent, Project, origin, and kind; "
        "Model and Provider rows include streaming speed, throughput including wait, "
        "Provider decode speed and first-token median, p95, and average"
    ),
    "runs": "Show Run outcomes, duration and cost percentiles, and notable Runs",
    "compactions": "Show checkpoint counts, reclaimed context, Strategies, and top Sessions",
    "errors": "Show Run errors and failed Model requests by kind, Provider, Model, and Agent",
    "failures": (
        "Show failed Model requests by failure class with time to failure, HTTP status, "
        "Provider, and Model, and the hours with the most failures"
    ),
    "tools": "Show Tool calls, rejections, latency, and rejection codes",
    "skills": "Show Skill offers, activations, and evidence-backed offer conversion",
}


CONFIG_HELP = {
    "list": "List public Settings paths and metadata",
    "describe": "Describe one public Settings path",
    "effective": "Show all normalized public Settings values",
    "raw": "Show the internal settings.json document for diagnostics",
    "get": "Show one effective public Settings value",
    "set": "Set one public Settings path",
    "unset": "Remove one configured Settings override",
    "patch": "Apply multiple Settings changes atomically",
}


DEBUG_HELP = {
    "status": "Show debug mode state and trace count",
    "traces": "List stored debug trace metadata",
    "trace": "Show one stored debug trace as JSON",
    "clear": "Delete all stored debug traces",
    "probe": "Fetch one provider's models endpoint and preview the response",
}


PERFORMANCE_HELP = {
    "status": "Show slowest operations, key gauges, recent Event Loop stalls and recording",
    "record-start": "Start recording a performance timeline",
    "record-stop": "Stop the active recording and write its trace file",
    "recordings": "List stored performance recordings, newest first",
    "memory": "Measure private RAM by process group on the server",
    "allocations-start": (
        "Sample server RAM growth alongside Python code activity. "
        "Samples cannot assign exact bytes to a line"
    ),
    "allocations-stop": ("Stop sampling or read the last automatic result and show memory growth"),
    "heap": "Count the objects the garbage collector tracks, by type and module",
    "history": "Show stored 10-minute summaries, also from earlier server processes",
    "report": (
        "Rank slow operations, Event Loop stalls, slow Model requests, request storms and RAM "
        "growth and compare them with an earlier period or build"
    ),
    "evidence": "List or show the diagnoses the server saves on a RAM jump or a long stall",
}


DOCTOR_HELP = {
    "settings": "Validate the target data-dir settings.json",
    "config": "Validate registered JSON documents and ignored credential files in the data-dir",
    "report": "Write a recovery report that the user can give to any AI assistant",
}


AUTOSTART_HELP = {
    "enable": "Start vBot at logon (Windows) or at boot as a systemd user unit (Linux)",
    "disable": "Remove this installation's logon registration",
    "status": "Show whether this installation starts at logon or boot",
}


TOOL_HELP = {"list": "List public registered tools"}


SKILL_HELP = {
    "list": "List effective skills and diagnostics",
    "inventory": "List every skill from every source with policy state",
    "read": "Read editable skills in a global or private agent scope",
    "create": "Create a skill in a global or private agent scope",
    "update": "Replace a skill's SKILL.md in an editable scope",
    "delete": "Delete a skill from an editable scope into its archive",
    "write-file": "Write one supporting file inside an editable skill",
    "remove-file": "Remove one supporting file from an editable skill",
    "disable": "Turn one skill package off for every Agent and project",
    "enable": "Turn a skill package that was turned off back on",
    "share": "Share one agent's private skill with other agents",
    "unshare": "Stop sharing one agent's private skill",
    "history": "List recorded changes of an editable scope's skills, newest first",
    "revert": "Take back the changes of one or more skill revisions",
    "archived": "List the deleted skills kept in an editable scope's archive",
    "restore": "Restore an archived skill under its name",
    "purge": "Permanently delete one archived skill",
    "pin": "Pin a skill so reflection and Librarian passes leave it unchanged",
    "unpin": "Unpin a skill so reflection and Librarian passes may change it again",
}


LIBRARIAN_HELP = {
    "status": (
        "Show the Librarian's recent passes, or one agent's passes, skill changes and next pass"
    ),
    "run": "Start a Librarian pass of an agent now, regardless of the interval",
    "undo": "Undo every Skill change of one Librarian pass and show the resulting status",
}


MEMORY_HELP = {
    "list": "List pinned Memory entries for an Identity Agent or Project",
    "add": "Add one pinned memory entry",
    "replace": "Replace one pinned memory entry's content",
    "remove": "Remove one pinned memory entry",
    "history": "List recorded Memory changes, newest first",
    "show": "Show Memory entries as they were after a revision",
    "diff": "Compare Memory between two revisions, or a revision and now",
    "revert": "Take back the changes of one or more revisions",
}


class _TargetArgument(argparse.Action):
    """A repeated instance selector must name the same target."""

    @override
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        supplied = getattr(namespace, "_target_arguments", {})
        if self.dest in supplied and supplied[self.dest] != values:
            raise argparse.ArgumentError(
                self,
                f"{option_string} was given conflicting values; pass one value for {option_string}",
            )
        namespace._target_arguments = {**supplied, self.dest: values}
        setattr(namespace, self.dest, values)


def server_url_argument(raw: str) -> str:
    """Accept a server address :func:`parse_server_url` can read; keep its spelling.

    The command reports how it read the address (``Note:``) when it resolves it.
    """
    from cli._server_target import parse_server_url

    try:
        parse_server_url(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return raw.strip()


def _add_target_arguments(
    parser: argparse.ArgumentParser,
    *,
    default_host: str | None = DEFAULT_HOST,
    url: bool = True,
) -> None:
    parser.add_argument(
        "--host",
        action=_TargetArgument,
        default=default_host,
        help=(
            f"Server host (default: {default_host})"
            if default_host is not None
            else "Server host override; omission uses this command's instance selection"
        ),
    )
    parser.add_argument(
        "--port",
        action=_TargetArgument,
        type=int,
        help=f"Server port; normally --port > VBOT_SERVER_PORT > local Settings > {DEFAULT_PORT}",
    )
    if url:
        parser.add_argument(
            "--url",
            action=_TargetArgument,
            type=server_url_argument,
            metavar="<url>",
            help=(
                "Server address, such as https://vbot.example.com, instead of --host and --port. "
                "A server that requires login needs a sign-in from vbot devices pair. "
                "Omit to use VBOT_SERVER_URL when it is set, else the local server"
            ),
        )
    parser.add_argument(
        "--data-dir",
        action=_TargetArgument,
        help="Local instance configuration directory; does not redirect RPC state on the server",
    )


def _add_ssh_directory(parser: argparse._ActionsContainer) -> None:
    parser.add_argument(
        "--ssh",
        nargs=2,
        metavar=("<host>", "<absolute-path>"),
        help=(
            "Work in this directory on an SSH host known to the vBot server. "
            "An SSH Run requires explicit Full Access for its Agent or Session. "
            "An inherited restriction blocks the Run."
        ),
    )


def _wait_seconds(value: str) -> float:
    try:
        seconds = float(value)
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"expected finite seconds of 0 or more, got {value!r}")


def _add_wait_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--wait",
        type=_wait_seconds,
        metavar="SECONDS",
        help="Wait this many seconds after the Run is confirmed. Use 0 for its current state. "
        "If still pending, exit 0 with a read-only continuation. Omit to wait until it ends.",
    )


def _json_object_argument(raw: str) -> dict[str, object]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("value must be a JSON object")
    return value


def permissions_argument(raw: str) -> PresetName | dict[str, object]:
    """``--permissions``: a preset name or a JSON rule set object, for Agents and Cron jobs."""
    if raw.lstrip().startswith("{"):
        return _json_object_argument(raw)
    # Loaded when the option is parsed, so building the parser skips the rule stack.
    from core.permissions import PermissionRulesError, preset_name

    try:
        return preset_name(raw)
    except PermissionRulesError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


# Nested command groups: ``(area, group)`` -> what the group holds.
GROUP_HELP = {
    ("statistics", "period"): "Inspect or change the shared measurement period",
    ("debug", "speech"): "Inspect or clear retained speech recognition recordings",
    ("project", "override"): "Set or clear the override of one Agent in a Project team",
    (
        "session",
        "permissions",
    ): "Inspect Session access and manage the operator's profile selection and grants",
    ("session", "policy"): "Set or clear a Session Policy override",
    ("session", "channel"): "Link a Session to a Channel conversation for outbound replies",
    ("channel", "token"): "Set or rotate a Channel bot token",
    ("channel", "telegram"): "Connect Telegram bots and manage the people and groups using them",
    (
        "channel",
        "whatsapp",
    ): "Set up a WhatsApp Channel, pair a device and choose its account history",
    ("channel", "admin"): "Grant or revoke a user's admin access in one group",
    ("channel", "member-tools"): "Set the Tools available to group members",
    ("prompt", "layout"): "Replace or reset the order and enabled states of System Prompt blocks",
    ("provider", "custom"): "List, save and delete Custom Providers",
    ("provider", "history"): "Show or clear recorded Provider usage-limit observations",
    ("provider", "key"): "Set or remove the API key of a Provider",
    ("provider", "connection"): "Check the login and device-flow state of a Provider",
    ("model", "favorite"): "List or change favorite Models across all Model pickers",
    ("task-model", "local"): "Inspect, install or unload Task Model engines on the server",
    ("task-model", "target"): "List the targets available for a task type",
    ("task-model", "option"): "Show, set or unset the options of a task target",
    ("skill", "file"): "Write or remove supporting files of an editable Skill",
    ("performance", "record"): "Start and stop recording a performance timeline",
    ("performance", "allocations"): "Investigate memory growth on the server",
}


def _json_array_argument(raw: str) -> list[object]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(value, list):
        raise argparse.ArgumentTypeError("value must be a JSON array")
    return value


def _add_text_file_argument(
    parser: argparse.ArgumentParser | argparse._MutuallyExclusiveGroup,
    *,
    content: str,
    dest: str = "content_file",
) -> None:
    parser.add_argument(
        "--file",
        dest=dest,
        metavar="<path>",
        help=f"Read {content} from UTF-8 (with or without BOM) or UTF-16 with BOM.",
    )


def _add_command_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    command: str,
    help_text: str,
    *,
    example: str | None = None,
    remote: bool = True,
) -> argparse.ArgumentParser:
    """Add one command with the target options; ``remote=False`` leaves out ``--url``."""
    original_subparsers = subparsers
    area = subparsers._prog_prefix.removeprefix("vbot ")
    path = COMMAND_PATHS.get(area, {}).get(command, (command,))
    if example is not None:
        example = example.replace(f"{area} {command}", f"{area} {' '.join(path)}", 1)
    for group in path[:-1]:
        if group not in subparsers.choices:
            group_help = GROUP_HELP.get((area, group), f"Manage {group.replace('-', ' ')}")
            group_parser = subparsers.add_parser(group, help=group_help, description=group_help)
            group_parser.add_subparsers(dest=argparse.SUPPRESS, required=True)
        subparsers = next(
            action
            for action in subparsers.choices[group]._actions
            if isinstance(action, argparse._SubParsersAction)
        )
    description = help_text if example is None else f"{help_text}. Example: vbot {example}"
    command_parser = subparsers.add_parser(path[-1], help=help_text, description=description)
    if path != (command,):
        command_parser.set_defaults(command=command)
        original_subparsers.choices[command] = command_parser
    _add_target_arguments(command_parser, url=remote)
    return command_parser
