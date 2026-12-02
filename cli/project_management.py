"""Project management RPC commands for the vBot CLI.

The CLI is an accessor, not a second control plane: these commands call the
``project.*`` server RPC and render its deterministic, agent-facing output. They
never read or mutate project files directly. The project rides the explicit
``project_id`` dimension (Option 1) — there is no ``--project`` flag and no
``agent@projekt`` parsing here; the ``agent@projekt`` outer spelling belongs to
the positional agent argument of session/cron commands, parsed server-side.

``project add`` and ``project show`` render the **scan preview** the server
returns: the Team (callable agents discovered in the repo) plus the report
(everything unclean under what exists). An empty folder yields an empty team and
a clean report — a valid Project, not an error.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from cli._pagination import list_result
from cli._profile_review import profile_write_condition
from cli._recovery import format_command, target_options
from cli.archive_management import (
    permanent_delete_refusal,
    sessions_text,
    unfinished_permanent_delete,
)
from cli.formatting import bool_text as _bool_text
from cli.formatting import format_string_list as _format_string_list
from cli.formatting import record_fields, ssh_location
from cli.formatting import string_or_default as _string_or_default
from cli.permission_notes import permission_notes, with_notes
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from core.permissions import PermissionRulesError, apply_preset, preset_name

PROJECT_SET_FLAGS = (
    "--cwd",
    "--ssh",
    "--name",
    "--default-agent",
    "--clear-default-agent",
    "--default-model",
    "--clear-default-model",
    "--default-temperature",
    "--clear-default-temperature",
    "--default-top-p",
    "--clear-default-top-p",
    "--default-thinking-effort",
    "--clear-default-thinking-effort",
    "--sources",
    "--model-mappings",
    "--auto-load",
    "--context-commands",
    "--auto-instructions",
    "--folder-instructions",
    "--memory",
    "--enabled-bundled-skills",
    "--enabled-global-skills",
    "--disabled-project-skills",
)


def project_add(
    instance: ServerInstance,
    cwd: str | None,
    fields: Mapping[str, Any],
) -> CommandResult:
    """Create a project via ``project.add`` RPC and render the scan preview."""

    params: dict[str, Any] = dict(fields)
    if cwd is not None:
        params["cwd"] = cwd
    payload = _rpc_call(instance, "project.add", params)
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=_format_project_added(payload.data),
        instance=instance,
        data=public_fields(payload.data, "project", "scan"),
    )


def project_list(instance: ServerInstance) -> CommandResult:
    """Return formatted project list output from ``project.list`` RPC."""

    payload = _rpc_call(instance, "project.list", {})
    if not payload.ok:
        return payload.to_command_result()
    projects = payload.data.get("projects")
    if not isinstance(projects, list):
        return CommandResult(
            ok=False, message="RPC result missing projects list", instance=instance
        )
    if not all(isinstance(row, dict) for row in projects):
        return CommandResult(False, "RPC result contains an invalid Project record.", instance)
    return list_result(
        instance,
        projects,
        _format_project_rows,
        project=lambda rows: {
            "projects": [
                public_fields(
                    row,
                    "project_id",
                    "display_name",
                    "cwd",
                    "cwd_exists",
                    "ssh_directory",
                    "default_agent",
                )
                for row in rows
            ],
            **public_fields(payload.data, "order_revision"),
        },
    )


def project_show(instance: ServerInstance, project_id: str) -> CommandResult:
    """Return one project's config, Team, and report from ``project.show`` RPC."""

    payload = _rpc_call(instance, "project.show", {"project_id": project_id})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=_format_project_detail(payload.data),
        instance=instance,
        data=public_fields(payload.data, "project", "scan"),
    )


def project_set(
    instance: ServerInstance,
    project_id: str,
    changes: Mapping[str, Any],
) -> CommandResult:
    """Update a project via ``project.set`` RPC."""

    if not changes:
        return CommandResult(
            ok=False,
            message=f"no project fields provided; use one of: {', '.join(PROJECT_SET_FLAGS)}",
            instance=instance,
            refused=True,
        )
    params = {"project_id": project_id, **dict(changes)}
    payload = _rpc_call(instance, "project.set", params)
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=_format_project_operation("updated", payload.data, project_id),
        instance=instance,
        data=public_fields(payload.data, "project", "scan"),
    )


def project_set_override(
    instance: ServerInstance,
    project_id: str,
    agent_id: str,
    field: str,
    raw_value: str,
) -> CommandResult:
    """Set one Project Agent override and show the refreshed Project."""

    try:
        value = _coerce_override_value(field, raw_value)
    except ValueError as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance, refused=True)
    params = {
        "project_id": project_id,
        "agent_id": agent_id,
        "field": field,
        "value": value,
        **profile_write_condition(),
    }
    payload = _rpc_call(instance, "project.set_override", params)
    if not payload.ok:
        return payload.to_command_result()
    notes = (
        permission_notes(instance, value, agent_id=f"{agent_id}@{project_id}")
        if field == "permission_rules"
        else []
    )
    return CommandResult(
        ok=True,
        message=with_notes(
            _format_project_operation(
                f"set {agent_id}.{field} override on", payload.data, project_id
            ),
            notes,
        ),
        instance=instance,
        data={**public_fields(payload.data, "project", "scan"), "notes": notes},
    )


def project_clear_override(
    instance: ServerInstance,
    project_id: str,
    agent_id: str,
    field: str,
) -> CommandResult:
    """Clear one Project Agent override and show the refreshed Project."""

    payload = _rpc_call(
        instance,
        "project.clear_override",
        {
            "project_id": project_id,
            "agent_id": agent_id,
            "field": field,
            **profile_write_condition(),
        },
    )
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message=_format_project_operation(
            f"cleared {agent_id}.{field} override on", payload.data, project_id
        ),
        instance=instance,
        data=public_fields(payload.data, "project", "scan"),
    )


def project_remove(
    instance: ServerInstance,
    project_id: str,
    copy_rooted_agent_files: bool = False,
    permanent: bool = False,
    confirm: bool = False,
) -> CommandResult:
    """Archive a project as an archive entry via ``project.rm`` RPC, or delete it permanently.

    A permanent deletion cannot be undone, so it needs ``confirm`` (``--yes``).
    The repo itself is never touched.
    """

    if permanent and not confirm:
        command: tuple[str, ...] = ("vbot", "project", "remove", project_id)
        if copy_rooted_agent_files:
            command += ("--copy-rooted-agent-files",)
        return CommandResult(
            ok=False,
            message=permanent_delete_refusal(
                instance, f"project {project_id}", (*command, "--permanent")
            ),
            instance=instance,
            refused=True,
        )
    params: dict[str, object] = {"project_id": project_id}
    if copy_rooted_agent_files:
        params["copy_rooted_agent_identity_files"] = True
    if permanent:
        params["permanent"] = True
    payload = _rpc_call(instance, "project.rm", params)
    if not payload.ok:
        return payload.to_command_result()
    removed_id = _string_or_default(payload.data.get("project_id"), project_id)
    entry_id = _string_or_default(payload.data.get("archive_entry_id"), "-")
    sessions = sessions_text(payload.data.get("session_count"))
    attention: tuple[str, ...] = ()
    ok = True
    if payload.data.get("purged") is True:
        lines = [f"removed project {removed_id} permanently ({sessions}); the repo is untouched"]
    elif permanent:
        clause, attention, ok = unfinished_permanent_delete(instance, payload.data, entry_id)
        lines = [
            f"removed project {removed_id} (archived as archive entry {entry_id}, {sessions}), "
            f"{clause}"
        ]
    else:
        restore = format_command(
            ("vbot", "archive", "restore", entry_id, *target_options(instance))
        )
        lines = [
            f"removed project {removed_id} (archived as archive entry {entry_id}, {sessions}); "
            f"restore with: {restore}"
        ]
    if "affected_agent_ids" in payload.data:
        lines.append(
            "default_project_cleared_for: "
            f"{_format_string_list(payload.data.get('affected_agent_ids'))}"
        )
    if "copied_files" in payload.data:
        lines.extend(_format_agent_file_effects("copied_files", payload.data.get("copied_files")))
    if "backed_up_files" in payload.data:
        lines.extend(
            _format_agent_file_effects("backed_up_files", payload.data.get("backed_up_files"))
        )
    return CommandResult(
        ok=ok,
        message="\n".join(lines),
        instance=instance,
        attention=attention,
        data=public_fields(
            payload.data,
            "project_id",
            "affected_agent_ids",
            "copied_files",
            "backed_up_files",
            "session_count",
            "archive_entry_id",
            "purged",
            "purge_pending",
            "purge_reason",
        ),
    )


def project_detect(
    instance: ServerInstance, cwd: str | None, ssh_directory: dict[str, str] | None = None
) -> CommandResult:
    """Report detected repository Sources via `project.detect` RPC."""

    params: dict[str, Any] = {} if cwd is None else {"cwd": cwd}
    if ssh_directory is not None:
        params["ssh_directory"] = ssh_directory
    payload = _rpc_call(instance, "project.detect", params)
    if not payload.ok:
        return payload.to_command_result()
    target = _project_directory(params) if params else "the server working directory"
    if payload.data.get("cwd_exists") is not True:
        return CommandResult(
            ok=True,
            message=(
                f"no directory at {target}; nothing to detect (a nonexistent path is not an error)"
            ),
            instance=instance,
            data=public_fields(payload.data, "cwd_exists", "sources"),
        )
    lines = [f"detected project facts for {target}:"]
    for source in payload.data.get("sources", []):
        if not isinstance(source, dict):
            continue
        lines.append(
            f"{source.get('id', '?')}: agents={source.get('agents', 0)} "
            f"skills={source.get('skills', 0)} paths={_format_string_list(source.get('paths'))}"
        )
        if source.get("problem"):
            lines.append(f"  problem: {source['problem']}")
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data=public_fields(payload.data, "cwd_exists", "sources"),
    )


def _format_project_added(data: Mapping[str, Any]) -> str:
    project = data.get("project")
    project_id = "?"
    if isinstance(project, dict):
        project_id = _string_or_default(project.get("project_id"), "?")
    lines = [f"added project {project_id}"]
    lines.extend(_project_config_lines(project))
    lines.extend(_scan_lines(data.get("scan")))
    return "\n".join(lines)


def _format_project_detail(data: Mapping[str, Any]) -> str:
    project = data.get("project")
    project_id = "?"
    if isinstance(project, dict):
        project_id = _string_or_default(project.get("project_id"), "?")
    lines = [f"project {project_id}:"]
    lines.extend(_project_config_lines(project))
    lines.extend(_scan_lines(data.get("scan")))
    return "\n".join(lines)


def _format_project_operation(action: str, data: Mapping[str, Any], fallback_id: str) -> str:
    project = data.get("project")
    project_id = fallback_id
    if isinstance(project, dict):
        project_id = _string_or_default(project.get("project_id"), fallback_id)
        if set(project) <= {"project_id"} and data.get("scan") is None:
            return f"{action} project {project_id}"
    lines = [f"{action} project {project_id}"]
    lines.extend(_project_config_lines(project))
    lines.extend(_scan_lines(data.get("scan")))
    return "\n".join(lines)


def _switch_text(value: object) -> str:
    return "off" if value is False else "on"


def _auto_instructions_text(project: dict[str, Any]) -> str:
    """``on (AGENTS.md)``: the switch, then the file it loads or would load."""
    status = project.get("instruction_status")
    main_file = status.get("main_file") if isinstance(status, dict) else None
    found = main_file if isinstance(main_file, str) else "no instruction file found"
    return f"{_switch_text(project.get('auto_instructions'))} ({found})"


def _project_directory(project: Mapping[str, Any]) -> str:
    return ssh_location(project.get("ssh_directory")) or _string_or_default(project.get("cwd"), "-")


def _project_config_lines(project: object) -> list[str]:
    if not isinstance(project, dict):
        return ["  config: invalid project entry"]
    temperature = _number_or_default(project.get("default_temperature"), "-")
    top_p = _number_or_default(project.get("default_top_p"), "-")
    thinking_effort = _thinking_effort_text(project.get("default_thinking_effort"))
    lines = [
        f"  display_name: {_string_or_default(project.get('display_name'), '-')}",
        f"  cwd: {_project_directory(project)}",
        f"  cwd_exists: {_bool_text(project.get('cwd_exists'))}",
        f"  default_agent: {_string_or_default(project.get('default_agent'), '-')}",
        f"  default_model: {_string_or_default(project.get('default_model'), '-')}",
        f"  default_temperature: {temperature}",
        f"  default_top_p: {top_p}",
        f"  default_thinking_effort: {thinking_effort}",
        f"  sources: {len(project.get('sources', []))}",
        f"  auto_instructions: {_auto_instructions_text(project)}",
        f"  auto_load: {_format_string_list(project.get('auto_load'))}",
        f"  folder_instructions: {_switch_text(project.get('folder_instructions'))}",
        f"  memory_enabled: {_bool_text(project.get('memory_enabled'))}",
    ]
    if project.get("context_commands"):
        commands = json.dumps(project["context_commands"], ensure_ascii=False)
        lines.append(f"  context_commands: {commands}")
    status = project.get("instruction_status")
    missing = status.get("missing") if isinstance(status, dict) else None
    if missing:
        lines.append(f"  auto_load_missing: {_format_string_list(missing)}")
    optional_fields = (
        ("skills_bundled_enabled", "enabled_bundled_skills"),
        ("skills_global_enabled", "enabled_global_skills"),
        ("skills_project_disabled", "disabled_project_skills"),
    )
    for field, label in optional_fields:
        if field in project:
            lines.append(f"  {label}: {_format_string_list(project.get(field))}")
    for source in project.get("sources", []):
        if isinstance(source, dict):
            lines.append(
                f"    source={source.get('id', '?')} enabled={_bool_text(source.get('enabled'))}"
            )
            if "agent_paths" in source:
                lines.append(f"      agent_paths: {_format_string_list(source['agent_paths'])}")
    if project.get("model_mappings"):
        lines.append(f"  model_mappings: {_json_or_default(project['model_mappings'])}")
    return lines


def _scan_lines(scan: object) -> list[str]:
    if not isinstance(scan, dict):
        return []
    lines: list[str] = []
    lines.extend(_team_lines(scan.get("team")))
    lines.extend(_report_lines(scan.get("report")))
    for member in scan.get("shadowed", []):
        if isinstance(member, dict):
            lines.append(
                f"  shadowed: {member.get('agent_id', '?')} source={member.get('source', '?')} "
                f"path={member.get('source_path', '?')}"
            )
    return lines


def _team_lines(team: object) -> list[str]:
    if not isinstance(team, list) or not team:
        return ["  team: (empty)"]
    lines = ["  team:"]
    for member in team:
        lines.append(_team_member_line(member))
        if isinstance(member, dict):
            for translation in member.get("translations", []):
                if isinstance(translation, dict):
                    lines.append(
                        f"      {translation.get('setting', '?')}: "
                        f"{translation.get('status', '?')} - {translation.get('detail', '')}"
                    )
            if member.get("unavailable_reason"):
                lines.append(f"      unavailable: {member['unavailable_reason']}")
    return lines


def _team_member_line(member: object) -> str:
    if not isinstance(member, dict):
        return "    - invalid team member entry"
    agent_id = _string_or_default(member.get("agent_id"), "?")
    model = _string_or_default(member.get("model"), "-")
    description = _string_or_default(member.get("description"), "-")
    line = f"    - {agent_id} model={model} description={description}"
    if "source" in member:
        line += f" source={member['source']} status={member.get('status', '?')}"
    if "tools" in member:
        line = f"{line} tools={_format_string_list(member.get('tools'))}"
    if "denied_tools" in member:
        line = f"{line} denied_tools={_format_string_list(member.get('denied_tools'))}"
    if "overrides" in member:
        line = f"{line} overrides={_json_or_default(member.get('overrides'))}"
    effective = member.get("effective")
    if isinstance(effective, dict):
        rules = effective.get("permission_rules")
        if isinstance(rules, dict):
            value = rules.get("value")
            line += (
                f" permission_rules={'full-access' if value is None else _json_or_default(value)}"
            )
        line = f"{line} effective_sources={_effective_sources(effective)}"
    return line


def _report_lines(report: object) -> list[str]:
    if not isinstance(report, dict):
        return []
    findings = report.get("findings")
    if report.get("clean") is True or not isinstance(findings, list) or not findings:
        return ["  report: clean"]
    lines = ["  report:"]
    for finding in findings:
        lines.append(_finding_line(finding))
    return lines


def _finding_line(finding: object) -> str:
    if not isinstance(finding, dict):
        return "    - invalid finding entry"
    finding_type = _string_or_default(finding.get("type"), "?")
    detail = _string_or_default(finding.get("detail"), "-")
    agent_id = finding.get("agent_id")
    line = f"    - [{finding_type}] {detail}"
    if isinstance(agent_id, str) and agent_id:
        line = f"{line} (agent {agent_id})"
    return line


def _format_project_rows(projects: Sequence[object]) -> str:
    if not projects:
        return "no projects configured"

    lines = ["projects:"]
    for project in projects:
        lines.append(_format_project_row(project))
    return "\n".join(lines)


def _format_project_row(project: object) -> str:
    if not isinstance(project, dict):
        return "- invalid project entry"

    project_id = _string_or_default(project.get("project_id"), "?")
    display_name = _string_or_default(project.get("display_name"), "?")
    cwd = _project_directory(project)
    default_agent = _string_or_default(project.get("default_agent"), "-")
    return record_fields(
        [
            f"- id={project_id}",
            f" name={display_name}",
            f" cwd={cwd}",
            f" cwd_exists={_bool_text(project.get('cwd_exists'))}",
            f" default_agent={default_agent}",
        ],
        separator="",
    )


def _number_or_default(value: object, default: str) -> str:
    # bool is an int subclass; never render a stray boolean as a number.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


def _thinking_effort_text(value: object) -> str:
    # null = no project default; "" = explicit provider default; else the level.
    if value is None:
        return "-"
    if value == "":
        return "(provider default)"
    if isinstance(value, str):
        return value
    return "-"


def _coerce_override_value(field: str, raw_value: str) -> object:
    if field == "project_memory_enabled":
        if raw_value not in {"true", "false"}:
            raise ValueError("project_memory_enabled override must be true or false")
        return raw_value == "true"
    if field in {"temperature", "top_p"}:
        try:
            return float(raw_value)
        except ValueError as exc:
            raise ValueError(f"{field} override must be a number") from exc
    if field == "permission_rules" and not raw_value.lstrip().startswith("{"):
        return _preset_rules(raw_value)
    if field in {"compaction_policy", "tool_access", "tool_loading", "permission_rules"}:
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} override is invalid JSON: {exc.msg}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{field} override must be a JSON object")
        return value
    return raw_value


def _preset_rules(raw_value: str) -> object:
    """The rule set of a named preset, as an override value."""
    try:
        name = preset_name(raw_value)
    except PermissionRulesError as exc:
        raise ValueError(str(exc)) from exc
    # full-access is the explicit full set: it overrides the repository's rules and the
    # shared default; `project override clear ... permission_rules` follows them instead.
    return apply_preset(name, None)


def _json_or_default(value: object) -> str:
    if value is None:
        return "-"
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _effective_sources(value: object) -> str:
    if not isinstance(value, dict):
        return "-"
    sources = {
        field: detail.get("source")
        for field, detail in value.items()
        if isinstance(field, str) and isinstance(detail, dict)
    }
    if not sources:
        return "-"
    return _json_or_default(sources)


def _format_agent_file_effects(label: str, value: object) -> list[str]:
    if not isinstance(value, dict) or not value:
        return [f"{label}: -"]
    lines = [f"{label}:"]
    for agent_id in sorted(value):
        lines.append(f"  {agent_id}: {_format_string_list(value[agent_id])}")
    return lines
