"""Skill management RPC commands for the vBot CLI."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from difflib import get_close_matches
from pathlib import Path
from typing import Any

from cli._pagination import grouped_list_result, list_result, revision_pages, revision_result
from cli._recovery import format_command, target_options
from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_AGENT_NOT_FOUND = "agent_not_found"
_SKILL_NOT_FOUND = "skill_not_found"


def skill_install(
    instance: ServerInstance,
    source: str,
    scope: str,
    *,
    path: str | None = None,
    ref: str | None = None,
    shell_cli_token: str | None = None,
    dry_run: bool = False,
    replace: bool = False,
    confirm: bool = False,
) -> CommandResult:
    """Import a package through the server's shared Skill write owner."""
    if replace and not confirm and not dry_run:
        return CommandResult(
            ok=False,
            instance=instance,
            message=(
                "Replacing a complete Skill requires --replace --yes; "
                "inspect it with --dry-run first."
            ),
            refused=True,
        )
    local = instance.host in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}
    if scope == "own":
        agent_id = os.environ.get("VBOT_RUN_AGENT_ID", "").strip()
        if (
            not local
            or not agent_id
            or not os.environ.get("VBOT_RUN_SESSION_ID")
            or os.environ.get("VBOT_RUN_PROJECT_ID")
        ):
            return CommandResult(
                ok=False,
                instance=instance,
                message=(
                    "--scope own requires an Identity Agent's vBot Run on this server. "
                    "Use --scope global or --scope agent:<id> for an explicit target."
                ),
                refused=True,
            )
        scope = f"agent:{agent_id}"
    if local and not source.lower().startswith(("http://", "https://")):
        source = str(Path(source).expanduser().absolute())
    # Remote paths are server-native, not parsed with the client's OS path grammar.
    params: dict[str, Any] = {
        "scope": scope,
        "source": source,
        "replace": replace,
        "dry_run": dry_run,
    }
    if path is not None:
        params["path"] = path
    if ref is not None:
        params["ref"] = ref
    method = "skill.install"
    if shell_cli_token is not None:
        method = "skill.install_cli"
        params["token"] = shell_cli_token
    payload = _rpc_call(instance, method, params)
    if not payload.ok:
        return payload.to_command_result()
    data = payload.data
    operation = data.get("operation")
    if operation not in {"installed", "replaced", "unchanged", "preview", "candidates"}:
        return CommandResult(
            ok=False,
            instance=instance,
            message=(
                "Skill install returned no valid outcome; inspect skill inventory before retrying."
            ),
        )
    lines = [
        f"{operation} skill {data.get('name') or 'packages'}",
        f"scope: {scope}",
        f"source: {data.get('source', '-')}",
    ]
    if data.get("name"):
        lines.extend(
            [
                f"path: {data.get('package_path')}",
                f"files: {data.get('files')}",
                f"sha256: {data.get('sha256')}",
            ]
        )
    candidates = data.get("candidates")
    if isinstance(candidates, list):
        for candidate in candidates:
            if isinstance(candidate, dict):
                lines.append(
                    f"- {candidate.get('path')}: {candidate.get('name')} - "
                    f"{candidate.get('description')}"
                )
                if "exists" in candidate:
                    lines.append(
                        f"  exists: {candidate['exists']}; unchanged: {candidate.get('unchanged')}"
                    )
    if operation in {"preview", "candidates"}:
        lines.append(
            "No files were written. Select --path when needed, then omit --dry-run to install."
        )
    else:
        lines.append(
            "Package saved and Skill catalog refreshed. Availability still follows disable "
            "policy, requirements and the Agent's Skill selection; "
            "check the skill Tool in the target Agent."
        )
    warnings = _string_list(data.get("warnings"))
    lines.extend(f"warning: {warning}" for warning in warnings)
    return CommandResult(
        ok=True,
        instance=instance,
        message="\n".join(lines),
        attention=tuple(warnings),
        data=public_fields(
            data,
            "operation",
            "scope",
            "source",
            "name",
            "package_path",
            "files",
            "sha256",
            "warnings",
            "candidates",
            "revision",
        ),
    )


def list_skills(instance: ServerInstance) -> CommandResult:
    """Return formatted Skill catalog output from `skill.list` RPC."""

    payload = _rpc_call(instance, "skill.list", {})
    if not payload.ok:
        return payload.to_command_result()
    skills = payload.data.get("skills")
    invalid = payload.data.get("invalid_skills", [])
    if not isinstance(invalid, list):
        return CommandResult(False, "The server returned no valid Skill diagnostics.", instance)
    if not isinstance(skills, list):
        return CommandResult(ok=False, message="RPC result missing skills list", instance=instance)
    result = grouped_list_result(
        instance,
        {"skills": skills, "invalid_skills": invalid or []},
        lambda groups: _format_skill_output(groups["skills"], groups["invalid_skills"]),
    )
    if invalid and result.ok:
        return replace(result, attention=("Some Skills could not be loaded; see diagnostics",))
    return result


def skill_read(instance: ServerInstance, scope: str, name: str | None = None) -> CommandResult:
    """Read editable Skills and their complete SKILL.md content in one scope."""

    payload = _rpc_call(instance, "skill.read", {"scope": scope})
    if not payload.ok:
        return payload.to_command_result()
    skills = payload.data.get("skills")
    if not isinstance(skills, list):
        return CommandResult(ok=False, message="RPC result missing skills list", instance=instance)
    invalid = payload.data.get("invalid_skills", [])
    if not isinstance(invalid, list):
        return CommandResult(False, "The server returned no valid Skill diagnostics.", instance)
    if name is not None:
        skills = [item for item in skills if isinstance(item, dict) and item.get("name") == name]
        # Failed packages may be identified only by their directory, not the declared name.
        if not skills and invalid:
            return CommandResult(
                False,
                f"Could not confirm whether {inline_text(name)} exists in {inline_text(scope)}. "
                "Some Skill packages could not be loaded. Retry the read.",
                instance,
            )
        if not skills:
            return CommandResult(
                ok=False,
                message=f"skill not found in {scope}: {name}; use vbot skill inventory",
                instance=instance,
            )
        if not isinstance(skills[0].get("content"), str):
            return CommandResult(False, _skill_read_error(name), instance)
    groups = {"skills": skills}
    if name is None and invalid:
        groups["invalid_skills"] = invalid
    result = grouped_list_result(
        instance,
        groups,
        lambda page: _format_editable_skills(scope, page["skills"], page.get("invalid_skills", [])),
        project=lambda page: {"scope": scope, **page},
    )
    if result.ok and "invalid_skills" in groups:
        return replace(
            result, attention=("Some Skill packages could not be loaded. Retry the read.",)
        )
    if result.ok and any(
        isinstance(row, dict) and not isinstance(row.get("content"), str) for row in skills
    ):
        return replace(result, attention=("Some Skill files could not be read. Retry the read.",))
    return result


def _skill_read_error(name: str) -> str:
    return f"Could not read SKILL.md for {inline_text(name)}. Retry the read."


def skill_inspect(instance: ServerInstance, entry_id: str) -> CommandResult:
    """Read an exact source package from the inventory without activating it."""
    payload = _rpc_call(instance, "skill.inspect", {"id": entry_id})
    if not payload.ok:
        return payload.to_command_result()
    content = payload.data.get("content")
    if not isinstance(content, str):
        return CommandResult(
            ok=False, message="RPC result missing Skill content", instance=instance
        )
    return CommandResult(
        ok=True,
        message=f"id: {entry_id}\n{content}",
        instance=instance,
        data={"id": entry_id, "content": content},
    )


def skill_create(
    instance: ServerInstance,
    scope: str,
    name: str,
    content: str,
    source: str | None,
) -> CommandResult:
    """Create a Skill in an editable scope."""

    params = {"scope": scope, "name": name, "content": content}
    if source is not None:
        params["source"] = source
    return _skill_write_result(instance, "skill.create", params)


def skill_update(
    instance: ServerInstance,
    scope: str,
    name: str,
    content: str,
    source: str | None,
) -> CommandResult:
    """Replace a Skill's SKILL.md in an editable scope."""

    params = {"scope": scope, "name": name, "content": content}
    if source is not None:
        params["source"] = source
    return _skill_write_result(instance, "skill.update", params)


def skill_delete(instance: ServerInstance, scope: str, name: str) -> CommandResult:
    """Move a Skill into its scope's archive; the result names how to restore it."""

    return _skill_write_result(instance, "skill.delete", {"scope": scope, "name": name})


def skill_set_pinned(
    instance: ServerInstance, scope: str, name: str, pinned: bool
) -> CommandResult:
    """Pin a Skill against background changes, or unpin it."""

    return _skill_write_result(
        instance, "skill.set_pinned", {"scope": scope, "name": name, "pinned": pinned}
    )


def skill_history(
    instance: ServerInstance,
    scope: str,
    name: str | None,
    limit: int,
    *,
    before: int | None = None,
    all_pages: bool = False,
) -> CommandResult:
    """Return the newest recorded Skill revisions of one scope (`skill.history` RPC)."""

    params: dict[str, Any] = {"scope": scope, "limit": limit}
    if name is not None:
        params["name"] = name
    if limit > 500:
        return CommandResult(
            False,
            "--limit takes 1 to 500 revisions per page. Use --all for every revision.",
            instance,
            refused=True,
        )
    data = revision_pages(
        instance,
        lambda cursor: _rpc_call(instance, "skill.history", {**params, **cursor}),
        limit=limit,
        before=before,
        all_pages=all_pages,
    )
    if isinstance(data, CommandResult):
        return data
    target = f"skill {name} in {scope}" if name is not None else scope

    def render(revisions: list[dict[str, Any]]) -> str:
        if not revisions:
            scope_note = f" before revision {before}" if before is not None else ""
            return f"no Skill changes recorded for {target}{scope_note}"
        lines = [f"Skill history of {target}: {len(revisions)} revisions, newest first"]
        for revision in revisions:
            lines.extend(format_skill_revision(revision))
        if "next_before" not in data and len(revisions) >= limit:
            lines.append(f"older revisions: re-run with a larger --limit than {limit}")
        options = format_command(("--scope", scope, *target_options(instance)))
        lines.append(f"undo with: vbot skill revert <revision>... {options}")
        return "\n".join(lines)

    command = ("vbot", "skill", "history", *((name,) if name is not None else ()), "--scope", scope)
    return revision_result(instance, data, render, command, limit=limit, all_pages=all_pages)


def skill_revert(instance: ServerInstance, scope: str, revisions: list[int]) -> CommandResult:
    """Undo the changes of one or more Skill revisions, all or none (`skill.revert` RPC)."""

    payload = _rpc_call(instance, "skill.revert", {"scope": scope, "revisions": revisions})
    if not payload.ok:
        return payload.to_command_result()
    named = ", ".join(str(revision) for revision in revisions)
    noun = "revisions" if len(revisions) > 1 else "revision"
    lines = [f"reverted {noun} {named} in {scope}"]
    for revision in _records(payload.data.get("revisions")):
        lines.extend(format_skill_revision(revision))
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data=public_fields(payload.data, "scope", "revisions"),
    )


def skill_archived(instance: ServerInstance, scope: str) -> CommandResult:
    """List the archived Skill packages of one scope (`skill.archived` RPC)."""

    payload = _rpc_call(instance, "skill.archived", {"scope": scope})
    if not payload.ok:
        return payload.to_command_result()
    archived = payload.data.get("archived")
    if not isinstance(archived, list) or not all(isinstance(row, dict) for row in archived):
        return CommandResult(False, "The server returned no valid archived Skills.", instance)
    return list_result(
        instance,
        archived,
        lambda rows: _archived_text(instance, scope, rows),
        project=lambda rows: {**payload.data, "archived": rows},
    )


def _archived_text(instance: ServerInstance, scope: str, archived: list[dict[str, Any]]) -> str:
    if not archived:
        return f"no archived skills in {scope}"
    lines = [f"archived skills in {scope}, newest first:"]
    lines.extend(_format_archived(entry) for entry in archived)
    options = format_command(("--scope", scope, *target_options(instance)))
    lines.append(f"restore with: vbot skill restore <archive-id> {options}")
    lines.append(f"delete permanently with: vbot skill purge <archive-id> {options} --yes")
    return "\n".join(lines)


def skill_restore(instance: ServerInstance, scope: str, archive_id: str) -> CommandResult:
    """Move an archived Skill back under its name (`skill.restore` RPC)."""

    return _skill_write_result(
        instance, "skill.restore", {"scope": scope, "archive_id": archive_id}
    )


def skill_purge(
    instance: ServerInstance, scope: str, archive_id: str, confirm: bool
) -> CommandResult:
    """Permanently delete one archived Skill after explicit confirmation."""

    if not confirm:
        return CommandResult(
            ok=False,
            message=(
                f"refusing to permanently delete archived skill {archive_id} from {scope} "
                "without confirmation; re-run with --yes"
            ),
            instance=instance,
            refused=True,
        )
    payload = _rpc_call(instance, "skill.purge", {"scope": scope, "archive_id": archive_id})
    if not payload.ok:
        return payload.to_command_result()
    purged = payload.data.get("purged")
    name = _string_or_default(purged.get("name") if isinstance(purged, dict) else None, "?")
    return CommandResult(
        ok=True,
        message=f"permanently deleted archived skill {name} ({archive_id}) from {scope}",
        instance=instance,
        data={"scope": scope, "archive_id": archive_id, "name": name},
    )


def skill_write_file(
    instance: ServerInstance,
    scope: str,
    name: str,
    path: str,
    content: str,
) -> CommandResult:
    """Write one supporting file inside an editable Skill."""

    return _skill_write_result(
        instance,
        "skill.write_file",
        {"scope": scope, "name": name, "path": path, "content": content},
    )


def skill_remove_file(
    instance: ServerInstance,
    scope: str,
    name: str,
    path: str,
    confirm: bool,
) -> CommandResult:
    """Remove one supporting file after explicit confirmation."""

    if not confirm:
        return CommandResult(
            ok=False,
            message=(
                f"refusing to remove {path} from skill {name} in {scope} without confirmation; "
                "re-run with --yes"
            ),
            instance=instance,
            refused=True,
        )
    return _skill_write_result(
        instance,
        "skill.remove_file",
        {"scope": scope, "name": name, "path": path},
    )


def skill_inventory(instance: ServerInstance) -> CommandResult:
    """Return formatted manager inventory output from `skill.inventory` RPC."""

    payload = _rpc_call(instance, "skill.inventory", {})
    if not payload.ok:
        return payload.to_command_result()
    groups = {
        name: payload.data.get(name, [])
        for name in ("skills", "archived", "stale_shared", "policy_diagnostics")
    }
    if "unavailable_archives" in payload.data:
        groups["unavailable_archives"] = payload.data["unavailable_archives"]
    if "skills" not in payload.data or not all(isinstance(rows, list) for rows in groups.values()):
        return CommandResult(False, "The server returned no valid Skill inventory.", instance)
    packages = _project_package_details(payload.data)
    if packages:
        groups["skills"] = [
            {**row, "project_selection": package.selection}
            if isinstance(row, dict)
            and (package := packages.get(_string_or_default(row.get("id"), "")))
            else row
            for row in groups["skills"]
        ]
    return grouped_list_result(
        instance,
        groups,
        lambda page: _format_inventory(instance, page, packages, has_skills=bool(groups["skills"])),
    )


def skill_set_disabled(instance: ServerInstance, target: str, disabled: bool) -> CommandResult:
    """Turn one skill package off, or on again, by its name or inventory id.

    Only that package changes; a same-named package from another source stays as
    it is. A name several packages share is refused with each package's id and
    source, so the caller can repeat the command with one id.
    """

    inventory = _rpc_call(instance, "skill.inventory", {"include_usage": False})
    if not inventory.ok:
        return inventory.to_command_result()
    skills = inventory.data.get("skills")
    if not isinstance(skills, list) or not all(
        isinstance(skill, dict)
        and _string_or_default(skill.get("id"), "")
        and _string_or_default(skill.get("name"), "")
        for skill in skills
    ):
        return CommandResult(False, "The server returned no valid Skill inventory.", instance)
    matches = [skill for skill in skills if skill.get("id") == target] or [
        skill
        for skill in skills
        if skill.get("name") == target and skill.get("status") != "invalid"
    ]
    if len(matches) > 1:
        packages = _project_package_details(inventory.data)
        lines = [f"several skill packages are named {inline_text(target)}; repeat with one id:"]
        for skill in matches:
            origin = _string_or_default(skill.get("origin"), "-")
            if skill.get("owner_id"):
                origin += f" of {skill['owner_id']}"
            line = f"- {skill['id']}  [{origin}]"
            if details := packages.get(skill["id"]):
                line += f"  {details.label}"
            lines.append(inline_text(line))
        return CommandResult(ok=False, message="\n".join(lines), instance=instance)
    entry_id = matches[0]["id"] if matches else target
    payload = _rpc_call(instance, "skill.set_disabled", {"id": entry_id, "disabled": disabled})
    if not payload.ok:
        failed = payload.to_command_result()
        if _failure_code(failed) == _SKILL_NOT_FOUND:
            return _skill_name_suggestions(instance, target, failed)
        return failed
    state = "disabled" if disabled else "enabled"
    name = _string_or_default(payload.data.get("name"), target)
    message = f"{state} skill {name}"
    if details := _project_package_details(inventory.data, switched_id=entry_id).get(entry_id):
        message += f"  [{details.label}]"
    return CommandResult(
        ok=True,
        message=inline_text(message),
        instance=instance,
        data={"id": entry_id, "name": name, "disabled": disabled},
    )


def _failure_code(failed: CommandResult) -> str | None:
    return failed.failure.code if failed.failure is not None else None


def _skill_name_suggestions(
    instance: ServerInstance, name: str, failed: CommandResult
) -> CommandResult:
    """Attach known skill names to an unknown-name failure for one-retry fixes."""

    inventory_payload = _rpc_call(instance, "skill.inventory", {"include_usage": False})
    names: list[str] = []
    if inventory_payload.ok:
        skills = inventory_payload.data.get("skills")
        if isinstance(skills, list):
            names = sorted(
                set(
                    _string_list([skill.get("name") for skill in skills if isinstance(skill, dict)])
                )
            )
    close = get_close_matches(name, names, n=1)
    lines = [failed.message]
    if close:
        lines.append(f"did you mean: {close[0]}")
    if names:
        lines.append(f"known skills: {', '.join(names)}")
    return CommandResult(
        ok=False, message="\n".join(lines), instance=instance, failure=failed.failure
    )


def _agent_id_suggestions(
    instance: ServerInstance, requested: Sequence[str], failed: CommandResult
) -> CommandResult:
    """Attach known agent ids to an unknown-agent failure.

    The server rejects the first unknown id in request order, so the suggestion
    targets the first requested id missing from the current Agent list.
    """

    listing = _rpc_call(instance, "agent.list", {})
    agents = listing.data.get("agents") if listing.ok else None
    names: list[str] = []
    if isinstance(agents, list):
        for agent in agents:
            if isinstance(agent, dict) and isinstance(agent.get("id"), str):
                names.append(agent["id"])
    unknown = next((agent_id for agent_id in requested if agent_id not in names), None)
    close = get_close_matches(unknown, names, n=1) if unknown is not None else []
    lines = [failed.message]
    if close:
        lines.append(f"did you mean: {close[0]}")
    if names:
        lines.append(f"available agents: {', '.join(names)}")
    return CommandResult(
        ok=False, message="\n".join(lines), instance=instance, failure=failed.failure
    )


def skill_share(
    instance: ServerInstance,
    agent_id: str,
    name: str,
    receivers: Sequence[str],
) -> CommandResult:
    """Share one agent's private skill with specific receiver agents."""

    payload = _rpc_call(
        instance,
        "skill.share",
        {"agent_id": agent_id, "name": name, "shared": True, "receivers": list(receivers)},
    )
    if not payload.ok:
        return _share_failure_result(
            instance, agent_id, name, payload.to_command_result(), receivers=receivers
        )
    return CommandResult(
        ok=True,
        message=(
            f"shared skill {name} from {agent_id} to: "
            f"{_format_receiver_list(payload.data.get('receivers'), receivers)}"
        ),
        instance=instance,
        data=public_fields(payload.data, "agent_id", "name", "shared", "receivers"),
    )


def _share_failure_result(
    instance: ServerInstance,
    agent_id: str,
    name: str,
    failed: CommandResult,
    *,
    receivers: Sequence[str] = (),
) -> CommandResult:
    """Route share/unshare failures to the matching candidate suggestion."""

    code = _failure_code(failed)
    if code == _AGENT_NOT_FOUND:
        return _agent_id_suggestions(instance, (agent_id, *receivers), failed)
    if code == _SKILL_NOT_FOUND:
        inventory_payload = _rpc_call(instance, "skill.inventory", {"include_usage": False})
        if not inventory_payload.ok:
            return CommandResult(
                ok=False,
                message=f"{failed.message}\ninventory lookup failed: {inventory_payload.message}",
                instance=instance,
                failure=failed.failure,
            )
        skills = inventory_payload.data.get("skills")
        if not isinstance(skills, list):
            return CommandResult(
                ok=False,
                message=f"{failed.message}\ninventory lookup returned no valid Skill list",
                instance=instance,
                failure=failed.failure,
            )
        owned = sorted(
            set(
                _string_list(
                    [
                        skill.get("name")
                        for skill in skills
                        if isinstance(skill, dict) and skill.get("owner_id") == agent_id
                    ]
                )
            )
        )
        lines = [failed.message]
        if owned:
            lines.append(f"{agent_id}'s private skills: {', '.join(owned)}")
        else:
            lines.append(f"{agent_id} owns no private skills")
        return CommandResult(
            ok=False, message="\n".join(lines), instance=instance, failure=failed.failure
        )
    return failed


def skill_unshare(instance: ServerInstance, agent_id: str, name: str) -> CommandResult:
    """Stop sharing one agent's private skill."""

    payload = _rpc_call(
        instance,
        "skill.share",
        {"agent_id": agent_id, "name": name, "shared": False},
    )
    if not payload.ok:
        return _share_failure_result(instance, agent_id, name, payload.to_command_result())
    return CommandResult(
        ok=True,
        message=f"unshared skill {name} from {agent_id}",
        instance=instance,
        data=public_fields(payload.data, "agent_id", "name", "shared", "receivers"),
    )


def _skill_write_result(
    instance: ServerInstance, method: str, params: Mapping[str, object]
) -> CommandResult:
    payload = _rpc_call(instance, method, dict(params))
    if not payload.ok:
        return payload.to_command_result()
    scope = _string_or_default(params.get("scope"), "?")
    name = _string_or_default(payload.data.get("name"), _string_or_default(params.get("name"), "?"))
    operation = _string_or_default(payload.data.get("operation"), method.removeprefix("skill."))
    warnings = _string_list(payload.data.get("warnings"))
    warning_text = "; ".join(warnings) if warnings else "-"
    lines = [f"{operation} skill {name}", f"scope: {scope}", f"warnings: {warning_text}"]
    archive_id = payload.data.get("archive_id")
    if method == "skill.delete" and isinstance(archive_id, str):
        lines.append(f"archived as {archive_id}")
        restore = (
            "vbot",
            "skill",
            "restore",
            archive_id,
            "--scope",
            scope,
            *target_options(instance),
        )
        lines.append(f"Undo: {format_command(restore)}")
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        attention=tuple(warnings),
        data={
            "scope": scope,
            "name": name,
            "operation": operation,
            **public_fields(payload.data, "archive_id", "path", "revision", "warnings"),
        },
    )


_REVISION_KIND_TEXT = {
    "baseline": "history starts with the existing package",
    "create": "created",
    "change": "changed",
    "external": "changed outside vBot",
    "restore": "restored from the archive",
    "pin": "pinned",
    "unpin": "unpinned",
}
_ARCHIVE_REASON_TEXT = {
    "deleted": "deleted",
    "inactive": "retired after long disuse",
    "published": "made global",
}
# What moved to the Skill that absorbed a merged one.
_FOLLOWED_TEXT = {
    "shared": "share with Agent {name}",
    "automation": "Automation '{name}'",
    "bootstrap": "bootstrap job {name}",
    "cron": "cron job {name}",
    "calendar": "calendar event {name}",
}


def _records(value: object) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _archive_reason(entry: Mapping[str, Any]) -> str:
    reason = entry.get("reason")
    absorbed_into = entry.get("absorbed_into")
    if reason == "absorbed" and isinstance(absorbed_into, str):
        return f"merged into {absorbed_into}"
    return _ARCHIVE_REASON_TEXT.get(str(reason), "reason unknown")


def format_skill_revision(revision: Mapping[str, Any]) -> list[str]:
    """Render one Skill history revision: a header line and one line per file."""
    kind = revision.get("kind")
    if kind == "revert":
        reverted = revision.get("reverts")
        targets = ", ".join(str(item) for item in reverted) if isinstance(reverted, list) else "?"
        what = f"revert of revision {targets}"
    elif kind == "archive":
        what = f"archived ({_archive_reason(revision)})"
    elif kind == "external" and revision.get("live") is False:
        what = "removed outside vBot"
    else:
        what = _REVISION_KIND_TEXT.get(str(kind), str(kind))
    header = (
        f"revision {revision.get('id')}  {_string_or_default(revision.get('at'), '?')}  "
        f"{_string_or_default(revision.get('skill'), '?')}  {what}"
    )
    actor = revision.get("actor")
    if kind not in ("baseline", "external") and isinstance(actor, str):
        header += f" by {actor}"
    origin = [
        f"{label} {revision[key]}"
        for label, key in (("session", "session_id"), ("run", "run_id"))
        if isinstance(revision.get(key), str)
    ]
    if origin:
        header += f" ({', '.join(origin)})"
    lines = [header]
    for change in _records(revision.get("files")):
        lines.append(
            f"  {_string_or_default(change.get('change'), '?')} "
            f"{_string_or_default(change.get('path'), '?')}"
        )
    target = _string_or_default(revision.get("absorbed_into"), "?")
    references = _records(revision.get("followed"))
    for reference in references:
        text = _FOLLOWED_TEXT.get(str(reference.get("kind")), "{name}")
        name = inline_text(_string_or_default(reference.get("name"), "?"))
        lines.append(f"  planned move to {target}: {text.format(name=name)}")
    if references:
        lines.append("  Individual moves can fail; the merge's Tool result reports failures.")
    return lines


def _format_archived(entry: Mapping[str, Any]) -> str:
    return (
        f"- {_string_or_default(entry.get('archive_id'), '?')}  "
        f"{_string_or_default(entry.get('name'), '?')}  "
        f"archived {_string_or_default(entry.get('archived_at'), '?')} "
        f"({_archive_reason(entry)}) by {_string_or_default(entry.get('archived_by'), '?')}"
    )


@dataclass(frozen=True)
class _ProjectPackage:
    label: str
    selection: dict[str, Any]


def _project_package_details(
    inventory: Mapping[str, Any], *, switched_id: str | None = None
) -> dict[str, _ProjectPackage]:
    """Resolve Project precedence across pages. A switch invalidates the old ordering."""
    packages = {
        skill["id"]: skill
        for skill in _records(inventory.get("skills"))
        if skill.get("source_kind") == "project"
        and isinstance(skill.get("id"), str)
        and (switched_id is None or switched_id == skill["id"])
    }
    if not packages:
        return {}
    choices = {}
    excluded = set()
    for project in _records(inventory.get("projects")):
        project_id = _string_or_default(project.get("project_id"), "")
        for name in _string_list(project.get("skills_project_disabled")):
            excluded.add((project_id, name))
        for choice in _records(project.get("skills")):
            choices[project_id, _string_or_default(choice.get("name"), "")] = choice

    details = {}
    for entry_id, skill in packages.items():
        project_id = _string_or_default(skill.get("project_id"), "?")
        key = (project_id, _string_or_default(skill.get("name"), ""))
        choice = choices.get(key, {})
        fields = [f"project: {project_id}"]
        if label := skill.get("source_label"):
            fields.append(f"package: {label}")
        blocked = key in excluded or choice.get("active") is False
        if switched_id is None:
            winner = choice.get("package_id")
            successor = _string_or_default(choice.get("next_package_id"), "")
            if skill.get("disabled"):
                fields.append("package off")
            elif winner == entry_id:
                fields.append("first in order" if blocked else "active in project")
                if successor:
                    label = packages.get(successor, {}).get("source_label") or successor
                    fields.append(f"next: {label}")
            elif successor == entry_id:
                fields.append("next in order")
            elif winner and skill.get("status") != "invalid":
                fields.append("shadowed")
        if blocked:
            fields.append("name excluded in project")
        selection = public_fields(choice, "active", "package_id", "next_package_id")
        if blocked:
            selection["active"] = False
        details[entry_id] = _ProjectPackage("; ".join(fields), selection)
    return details


def _format_inventory(
    instance: ServerInstance,
    data: object,
    packages: Mapping[str, _ProjectPackage],
    *,
    has_skills: bool,
) -> str:
    """Render the manager inventory payload as deterministic plain text."""

    if not isinstance(data, dict):
        return "skill inventory unavailable: unexpected RPC result"
    skills = data.get("skills")
    if not isinstance(skills, list):
        skills = []
    lines: list[str] = []
    if skills:
        lines.append("skills:")
        for skill in skills:
            lines.append(_format_inventory_row(skill, packages))
    elif not has_skills:
        lines.append("no skills found in any source")
    for scope in data.get("unavailable_archives", []):
        lines.append(
            f"Could not list the Skill Archive in {inline_text(str(scope))}. Retry the read."
        )
    archived = _records(data.get("archived"))
    if archived:
        lines.append("")
        target = format_command(target_options(instance))
        lines.append(
            "archived skills (restore with: "
            f"vbot skill restore <archive-id> --scope <scope> {target}):"
        )
        lines.extend(
            f"{_format_archived(entry)}; scope: {_string_or_default(entry.get('scope'), '?')}"
            for entry in archived
        )
    stale_shared = data.get("stale_shared")
    if isinstance(stale_shared, list) and stale_shared:
        lines.append("")
        lines.append("stale shared entries (owner or package no longer exists):")
        for entry in stale_shared:
            if isinstance(entry, dict):
                owner_id = _string_or_default(entry.get("agent_id"), "?")
                name = _string_or_default(entry.get("name"), "?")
                lines.append(f"- {owner_id}: {name}")
            else:
                lines.append("- invalid stale entry")
    policy_diagnostics = data.get("policy_diagnostics")
    if isinstance(policy_diagnostics, list) and policy_diagnostics:
        lines.append("")
        lines.append("policy diagnostics:")
        for diagnostic in policy_diagnostics:
            lines.append(f"- {_string_or_default(diagnostic, 'unknown problem')}")
    return "\n".join(lines)


def _format_inventory_row(skill: object, packages: Mapping[str, _ProjectPackage]) -> str:
    if not isinstance(skill, dict):
        return "- invalid inventory entry"
    name = _string_or_default(skill.get("name"), "?")
    description = _string_or_default(skill.get("description"), "?")
    origin = _string_or_default(skill.get("origin"), "-")
    owner_id = _string_or_default(skill.get("owner_id"), "-")
    status = _string_or_default(skill.get("status"), "?")
    shared_with = ", ".join(_string_list(skill.get("shared_with"))) or "-"
    details = [
        f"id: {skill.get('id', '?')}",
        f"editable_scope: {skill.get('editable_scope') or 'read-only'}",
        f"status: {status}",
        f"owner: {owner_id}",
        f"shared_with: {shared_with}",
    ]
    if package := packages.get(_string_or_default(skill.get("id"), "")):
        details.append(package.label)
    if skill.get("editable_scope"):
        details.append(f"created_by: {_string_or_default(skill.get('created_by'), 'unknown')}")
        details.append(f"pinned: {'yes' if skill.get('pinned') else 'no'}")
    if "uses" in skill:
        last_used = _string_or_default(skill.get("last_used_at"), "never")
        details.append(f"last_used: {last_used} ({skill.get('uses')} sessions)")
    missing = _string_list(skill.get("missing"))
    optional_missing = _string_list(skill.get("optional_missing"))
    if status == "unavailable" and missing:
        details.append(f"missing: {'; '.join(missing)}")
    if optional_missing:
        details.append(f"optional missing: {'; '.join(optional_missing)}")
    warnings = _string_list(skill.get("warnings"))
    if warnings:
        details.append(f"warnings: {'; '.join(warnings)}")
    return (
        inline_text(f"- {name}  {description}  [{origin}]")
        + "\n    "
        + inline_text("; ".join(details))
    )


def _format_receiver_list(value: object, fallback: Sequence[str]) -> str:
    receivers = value if isinstance(value, list) else list(fallback)
    return ", ".join(receivers) if receivers else "-"


def _format_skill_output(skills: Sequence[object], invalid_skills: Sequence[object]) -> str:
    parsed_invalid = invalid_skills if isinstance(invalid_skills, list) else []
    if not skills and not parsed_invalid:
        return "no skills configured"

    lines: list[str] = []
    if skills:
        lines.append("skills:")
        for skill in skills:
            lines.append(_format_skill_row(skill))

    if parsed_invalid:
        lines.append("")
        lines.append("invalid skills:")
        for diagnostic in parsed_invalid:
            lines.append(_format_invalid_skill_row(diagnostic))

    return "\n".join(lines)


def _format_editable_skills(scope: str, skills: Sequence[object], invalid: Sequence[object]) -> str:
    if not skills and not invalid:
        return f"no editable skills in {scope}"
    lines = [f"editable skills in {scope}:"] if skills else []
    for skill in skills:
        if not isinstance(skill, dict):
            lines.append("- invalid skill entry")
            continue
        name = _string_or_default(skill.get("name"), "?")
        description = _string_or_default(skill.get("description"), "?")
        raw_content = skill.get("content")
        content = raw_content if isinstance(raw_content, str) else _skill_read_error(name)
        lines.extend([f"--- {name} ---", f"description: {description}", content])
    if invalid:
        lines.append("Unloaded Skill packages (labels may be folder names):")
        lines.extend(inline_text(_format_invalid_skill_row(item)) for item in invalid)
    return "\n".join(lines)


def _format_skill_row(skill: object) -> str:
    if not isinstance(skill, dict):
        return "- ?  ?"

    name = _string_or_default(skill.get("name"), "?")
    description = _string_or_default(skill.get("description"), "?")
    suffix = _format_requirement_suffix(skill)
    return record_fields([f"- {name}", f"{description}{suffix}"], separator="  ")


def _format_requirement_suffix(skill: Mapping[str, Any]) -> str:
    state = _string_or_default(skill.get("state"), "available")
    requirements = skill.get("requirements")
    if not isinstance(requirements, dict):
        requirements = {}

    missing = _string_list(requirements.get("missing"))
    optional_missing = _string_list(requirements.get("optional_missing"))
    parts: list[str] = []
    if state != "available":
        detail = "; ".join(missing) if missing else state
        parts.append(f"{state}: {detail}")
    if optional_missing:
        parts.append(f"optional missing: {'; '.join(optional_missing)}")
    if not parts:
        return ""
    return f" ({'; '.join(parts)})"


def _format_invalid_skill_row(diagnostic: object) -> str:
    if not isinstance(diagnostic, dict):
        return "- ? (?): unknown error"

    name = _string_or_default(diagnostic.get("name"), "?")
    path = _string_or_default(diagnostic.get("path"), "?")
    warning = _first_warning(diagnostic.get("warnings"))
    return f"- {name} ({path}): {warning}"


def _first_warning(warnings: object) -> str:
    if isinstance(warnings, list) and warnings:
        first = warnings[0]
        if isinstance(first, str) and first:
            return first
    return "unknown error"


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]
