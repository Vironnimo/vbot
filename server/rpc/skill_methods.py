"""Skill mutation RPC handlers.

Write data-dir skill scopes for the UI/accessors: ``global`` (the user-curated
``<data_dir>/skills``) or ``agent:<agent_id>`` (a chosen agent's private home).
Never the project/repo scope — those are repo files authored with the ordinary
file tools. Writes use the one validated authoring service, with a human writer
for accessors and an Extension writer for service ingress. Scoped invalidation
makes changes live without a restart; package imports preserve the source
document. ``skill.delete`` moves the package into the home's archive.
Validation failures surface authoring diagnostics as an ``invalid_request`` error.

The same scopes expose the Skill history and archive: ``skill.history`` lists
revisions, ``skill.revert`` undoes some (a conflict is a ``domain_error`` whose
``data`` names the later revision), ``skill.archived`` / ``skill.restore`` /
``skill.purge`` manage archived packages and ``skill.set_pinned`` pins a Skill
against background changes.

The manager surface (``skill.inventory`` / ``skill.set_disabled`` / ``skill.share``)
reads every source without exclusions and mutates the Skills domain's policy file
(``skill.set_disabled`` turns one inventoried package off, a Project's own Skill in
its Project); both mutations invalidate live and publish the generic
resource-changed event with the ``skills`` kind. The inventory adds each package's
Skill use from Statistics.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Sequence
from contextlib import ExitStack
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast

from core.agents import AgentNotFoundError
from core.automation.skill_activity import recent_skill_activity
from core.projects import ProjectError
from core.settings import is_valid_agent_id
from core.skills import (
    HUMAN_WRITER,
    SkillAuthoringError,
    SkillPolicyError,
    SkillRegistry,
    SkillRevertConflictError,
    SkillRevertIncompleteError,
    SkillRevision,
    SkillWriter,
    SkillWriteResult,
)
from core.skills.authoring import SkillSource
from core.skills.policy import SkillPackageRef
from core.statistics.skills import SkillActivationUse
from core.utils.logging import get_logger
from core.utils.timestamps import (
    format_canonical_timestamp,
    parse_canonical_timestamp,
    utc_now_timestamp,
)
from core.utils.workers import BoundedWorkerPool, SharedRefresh
from server.events import RESOURCE_KIND_PROJECTS, RESOURCE_KIND_SKILLS
from server.extension_services import is_extension_service_call
from server.rpc._mutations import MutationHandler, serialized_mutation
from server.rpc.agent_refs import _agent_reference_lock, agent_profile_guard
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.errors import (
    RPC_ERROR_AGENT_NOT_FOUND,
    RPC_ERROR_DOMAIN,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_SKILL_NOT_FOUND,
    RpcError,
)
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.payloads import _invalid_skill_response
from server.rpc.permission_methods import cli_permission_errors
from server.rpc.statistics_methods import statistics_service
from server.rpc.validation import (
    _optional_bool,
    _optional_positive_integer,
    _optional_string,
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]

_GLOBAL_SCOPE = "global"
_AGENT_SCOPE_PREFIX = "agent:"
_LOGGER = get_logger("server.rpc.skills")
_SKILL_READ_WORKERS = BoundedWorkerPool(name="skill-manager", max_workers=1)
_SKILL_DOWNLOAD_WORKERS = BoundedWorkerPool(name="reviewed-skill-download", max_workers=4)
_DEFAULT_HISTORY_LIMIT = 50
_MAX_HISTORY_LIMIT = 500


def _writer() -> SkillWriter:
    """Service ingress never records a human writer or invents a Run identity."""
    return SkillWriter(actor="extension") if is_extension_service_call() else HUMAN_WRITER


def _validated_scope(state: Any, params: JsonObject) -> str:
    """Return the request's ``scope``, rejecting anything but global / agent:<id>.

    The ``agent:<id>`` id becomes a filesystem path segment, so it is validated with
    the canonical (traversal-safe) agent-id rule before any path is built, and it
    must name an **existing identity agent**: private skill homes are identity-only,
    so writing to an unknown id (e.g. a project-team slug) would create a stray
    ``agents/<id>/skills`` directory that no agent owns. A project or repo scope is
    rejected here — v1 write surfaces never target the repo.
    """
    scope = _required_string(params, "scope")
    if scope == _GLOBAL_SCOPE:
        return scope
    if scope.startswith(_AGENT_SCOPE_PREFIX):
        agent_id = scope[len(_AGENT_SCOPE_PREFIX) :]
        if not is_valid_agent_id(agent_id):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"invalid agent scope id: {agent_id!r}")
        if not state.runtime.agents.exists(agent_id):
            raise RpcError(
                RPC_ERROR_AGENT_NOT_FOUND,
                f"unknown agent for skill scope: {agent_id!r} (private skills are identity-only)",
            )
        return scope
    raise RpcError(
        RPC_ERROR_INVALID_REQUEST,
        f"unsupported skill scope: {scope!r} (use 'global' or 'agent:<id>')",
    )


def _scope_root(state: Any, scope: str) -> Path:
    if scope == _GLOBAL_SCOPE:
        return cast(Path, state.runtime.global_skills_dir)
    return cast(Path, state.runtime.agent_skills_dir(scope[len(_AGENT_SCOPE_PREFIX) :]))


async def _invalidate_scope(state: Any, scope: str) -> None:
    if scope == _GLOBAL_SCOPE:
        # A global write changes the shared pool every project/agent registry layers
        # over, so reload the whole registry (which also drops those caches).
        await state.runtime.reload_skills_async()
    else:
        state.runtime.invalidate_agent_skills(scope[len(_AGENT_SCOPE_PREFIX) :])


async def _write(
    state: Any,
    scope: str,
    write: Callable[[Path], SkillWriteResult],
    *,
    refresh: bool = True,
    params: JsonObject | None = None,
) -> JsonObject:
    """Run one authoring write, map its diagnostics to an RpcError, then invalidate.

    Every authoring operation changes the scope's packages or their history, so
    each success publishes one Skills invalidation for open views. ``refresh``
    false skips the registry invalidation for writes no registry sees (pins).
    """

    def write_package() -> SkillWriteResult:
        if params is not None and "expected_incarnation" in params:
            if scope == _GLOBAL_SCOPE:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "An Agent incarnation requires a private Skill scope.",
                )
            with agent_profile_guard(
                state.runtime.agents, scope.removeprefix(_AGENT_SCOPE_PREFIX), params
            ):
                return write(_scope_root(state, scope))
        return write(_scope_root(state, scope))

    try:
        result = await _SKILL_READ_WORKERS.run(write_package)
    except AgentNotFoundError as exc:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, str(exc)) from exc
    except SkillAuthoringError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "; ".join(exc.diagnostics)) from exc
    except OSError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if refresh:
        await _invalidate_scope(state, scope)
    _LOGGER.info(
        "Skill mutated (skill=%s scope=%s operation=%s)",
        result.name,
        scope,
        result.operation,
    )
    publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    response: JsonObject = {
        "name": result.name,
        "operation": result.operation,
        "warnings": list(result.warnings),
        "revision": result.revision,
    }
    if result.content_revision is not None:
        response["content_revision"] = result.content_revision
    if result.archive_id is not None:
        response["archive_id"] = result.archive_id
    return response


async def _skill_read(state: Any, params: JsonObject) -> JsonObject:
    return await _SKILL_READ_WORKERS.run(_read_skills, state, params)


def _read_skills(state: Any, params: JsonObject) -> JsonObject:
    """Return the editable skills of one scope, each with its full ``SKILL.md`` text.

    Scans only the scope's own directory (the data-dir global pool or an agent's
    private home), so bundled and project skills never appear — those are not
    editable here. The content lets the UI view and pre-fill an edit form.
    """
    scope = _validated_scope(state, params)
    registry = SkillRegistry.load(_scope_root(state, scope))
    skills: list[JsonObject] = []
    for skill in registry.list_all():
        row: JsonObject = {"name": skill.name, "description": skill.description}
        try:
            row["content"] = skill.path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            row.update(content=None, error="skill_unreadable")
        skills.append(row)
    invalid = [_invalid_skill_response(item) for item in registry.invalid_diagnostics()]
    return {"skills": skills, "invalid_skills": invalid} if invalid else {"skills": skills}


async def _skill_create(state: Any, params: JsonObject) -> JsonObject:
    writer = _writer()
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    name = _required_string(params, "name")
    content = _required_string(params, "content")
    source = _optional_string(params, "source")
    return await _write(
        state,
        scope,
        lambda root: state.runtime.skill_authoring.create(
            root, name, content, writer=writer, source=source
        ),
        params=params,
    )


async def _validated_install(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("skill.install"), "skill.install")
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    if scope == _GLOBAL_SCOPE and "expected_incarnation" in params:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "An Agent incarnation requires a private Skill scope."
        )
    source = _required_string(params, "source")
    path = _required_string(params, "path") if "path" in params else None
    ref = _required_string(params, "ref") if "ref" in params else None
    replace = _required_bool(params, "replace") if "replace" in params else False
    dry_run = _required_bool(params, "dry_run") if "dry_run" in params else False
    expected_sha256 = (
        _required_string(params, "expected_sha256") if "expected_sha256" in params else None
    )
    if expected_sha256 is not None and (
        len(expected_sha256) != 64
        or any(char not in "0123456789abcdef" for char in expected_sha256)
    ):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "expected_sha256 must be a SHA-256 digest")
    return {
        "scope": scope,
        "source": source,
        "path": path,
        "ref": ref,
        "replace": replace,
        "dry_run": dry_run,
        "return_choices": _optional_bool(params, "return_choices", default=False),
        "expected_sha256": expected_sha256,
    }


async def _skill_install(
    state: Any,
    params: JsonObject,
    *,
    archive: bytes | None = None,
    prepared: SkillSource | None = None,
    expected_incarnation: str | None = None,
) -> JsonObject:
    options = await _validated_install(state, params)
    scope = options.pop("scope")
    source = options.pop("source")
    writer = _writer()

    def install() -> Any:
        owner = scope.removeprefix(_AGENT_SCOPE_PREFIX)
        binding = (
            _package_binding(params)
            if expected_incarnation is None
            else {"expected_incarnation": expected_incarnation}
        )

        def publish(package: str | SkillSource) -> Any:
            return state.runtime.skill_authoring.install(
                _scope_root(state, scope),
                package,
                **options,
                archive=archive,
                writer=writer,
            )

        with agent_profile_guard(state.runtime.agents, owner, binding):
            if prepared is not None or archive is not None or not binding:
                return publish(prepared if prepared is not None else source)
        # Reject stale destinations before acquiring a source, but never hold
        # the Agent store lock across a download. Check again at publication.
        bundle = state.runtime.skill_authoring.acquire_source(source, ref=options["ref"])
        with agent_profile_guard(state.runtime.agents, owner, binding):
            return publish(bundle)

    try:
        result = await _SKILL_READ_WORKERS.run(install)
    except AgentNotFoundError as error:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, str(error)) from error
    except (SkillAuthoringError, OSError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    if result.operation in {"installed", "replaced", "unchanged"}:
        await _invalidate_scope(state, scope)
        if result.operation != "unchanged":
            _LOGGER.info(
                "Skill installed (skill=%s scope=%s operation=%s)",
                result.name,
                scope,
                result.operation,
            )
            publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    return {**result.to_dict(), "scope": scope}


async def _skill_install_cli(state: Any, params: JsonObject) -> JsonObject:
    """Acquire a remote package with live approval before taking Skill mutation locks."""
    _reject_unsupported(
        params,
        (rpc_request_fields("skill.install") - {"expected_incarnation"}) | {"token"},
        "skill.install_cli",
    )
    token = _required_string(params, "token")
    install_params = {key: value for key, value in params.items() if key != "token"}
    loop = asyncio.get_running_loop()
    with cli_permission_errors():
        review_url: Callable[[str | None], Coroutine[Any, Any, None]] = (
            state.runtime.shell_cli.download_url_review(token)
        )

        async def prepare(state: Any, params: JsonObject) -> JsonObject:
            options = await _validated_install(state, params)
            scope: str = options["scope"]
            if scope.startswith(_AGENT_SCOPE_PREFIX):
                agent = await _SKILL_READ_WORKERS.run(
                    state.runtime.agents.identify, scope.removeprefix(_AGENT_SCOPE_PREFIX)
                )
                options["incarnation"] = agent.created_at
            return options

        options = await _serialized_skill_mutation(prepare)(state, install_params)
        source = options["source"]

        def authorize(url: str) -> None:
            asyncio.run_coroutine_threadsafe(review_url(url), loop).result()

        try:
            bundle = await _SKILL_DOWNLOAD_WORKERS.run(
                state.runtime.skill_authoring.acquire_source,
                source,
                ref=options["ref"],
                review_url=authorize,
            )
        except (SkillAuthoringError, OSError) as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error

        async def publish(state: Any, params: JsonObject) -> JsonObject:
            # The process or its authority may have ended while the download or a
            # preceding mutation was in flight. Recheck without requesting approval.
            await review_url(None)
            return await _skill_install(
                state, params, prepared=bundle, expected_incarnation=options.get("incarnation")
            )

        return await _serialized_skill_mutation(publish)(state, install_params)


async def install_skill_upload(
    state: Any, params: JsonObject, *, data: bytes, filename: str
) -> JsonObject:
    """Binary HTTP ingress, sharing RPC validation, serialization and publication."""

    async def install(state: Any, params: JsonObject) -> JsonObject:
        return await _skill_install(state, params, archive=data)

    return await _serialized_skill_mutation(install)(state, {**params, "source": filename})


async def _skill_update(state: Any, params: JsonObject) -> JsonObject:
    writer = _writer()
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    name = _required_string(params, "name")
    content = _required_string(params, "content")
    source = _optional_string(params, "source")
    expected = (
        _required_string(params, "expected_content_revision")
        if "expected_content_revision" in params
        else None
    )
    return await _write(
        state,
        scope,
        lambda root: state.runtime.skill_authoring.edit(
            root, name, content, writer=writer, source=source, expected_content_revision=expected
        ),
        params=params,
    )


async def _skill_delete(state: Any, params: JsonObject) -> JsonObject:
    writer = _writer()
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    name = _required_string(params, "name")
    return await _write(
        state,
        scope,
        lambda root: state.runtime.skill_authoring.delete(root, name, writer=writer),
        params=params,
    )


async def _skill_set_pinned(state: Any, params: JsonObject) -> JsonObject:
    writer = _writer()
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    name = _required_string(params, "name")
    pinned = _required_bool(params, "pinned")
    return await _write(
        state,
        scope,
        lambda root: state.runtime.skill_authoring.set_pinned(root, name, pinned, writer=writer),
        refresh=False,
        params=params,
    )


async def _skill_activity(state: Any, params: JsonObject) -> JsonObject:
    """Recent cross-home Skill changes with the operator's undo targets."""
    _reject_unsupported(params, set(), "skill.activity")
    runtime = state.runtime
    try:
        return await _SKILL_READ_WORKERS.run(
            recent_skill_activity,
            agents=runtime.agents,
            authoring=runtime.skill_authoring,
            global_root=runtime.global_skills_dir,
            agent_root=runtime.agent_skills_dir,
            librarian=runtime.librarian,
            run_active=runtime.chat_run_manager.is_running,
        )
    except (SkillAuthoringError, OSError) as exc:
        raise RpcError(RPC_ERROR_DOMAIN, str(exc)) from exc


async def _skill_history(state: Any, params: JsonObject) -> JsonObject:
    return await _SKILL_READ_WORKERS.run(_read_history, state, params)


def _read_history(state: Any, params: JsonObject) -> JsonObject:
    """Return a writable home's revisions, or one Skill's, newest first."""
    _reject_unsupported(params, rpc_request_fields("skill.history"), "skill.history")
    scope = _validated_scope(state, params)
    name = _optional_string(params, "name")
    before = _optional_positive_integer(params, "before")
    limit = params.get("limit", _DEFAULT_HISTORY_LIMIT)
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= _MAX_HISTORY_LIMIT
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.limit must be an integer from 1 to {_MAX_HISTORY_LIMIT}",
        )
    try:
        revisions = state.runtime.skill_authoring.history(
            _scope_root(state, scope), name, limit=limit + 1, before=before
        )
    except (SkillAuthoringError, OSError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    return {
        "scope": scope,
        "revisions": [revision.to_dict() for revision in revisions[:limit]],
        "next_before": revisions[limit - 1].id if len(revisions) > limit else None,
    }


async def _skill_revert(state: Any, params: JsonObject) -> JsonObject:
    """Undo or resume the named revisions of one home."""
    _reject_unsupported(params, rpc_request_fields("skill.revert"), "skill.revert")
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    revision_ids = params.get("revisions")
    if (
        not isinstance(revision_ids, list)
        or not revision_ids
        or any(
            isinstance(item, bool) or not isinstance(item, int) or item <= 0
            for item in revision_ids
        )
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.revisions must be a non-empty list of positive integers",
        )
    if "expected_incarnation" in params and scope == _GLOBAL_SCOPE:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "An Agent incarnation requires a private Skill scope."
        )
    writer = _writer()

    def revert() -> list[SkillRevision]:
        with agent_profile_guard(
            state.runtime.agents, scope.removeprefix(_AGENT_SCOPE_PREFIX), params
        ):
            revisions: list[SkillRevision] = state.runtime.skill_authoring.revert(
                _scope_root(state, scope), revision_ids, writer=writer
            )
            return revisions

    try:
        revisions = await _SKILL_READ_WORKERS.run(revert)
    except AgentNotFoundError as exc:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, str(exc)) from exc
    except SkillRevertConflictError as exc:
        raise RpcError(
            RPC_ERROR_DOMAIN,
            str(exc),
            data={"revision": exc.revision, "later": exc.later, "skill": exc.skill_name},
        ) from exc
    except SkillRevertIncompleteError as exc:
        raise RpcError(
            "skill_revert_pending", str(exc), data={"revisions": list(exc.revision_ids)}
        ) from exc
    except (SkillAuthoringError, OSError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    await _invalidate_scope(state, scope)
    _LOGGER.info("Skill revisions reverted (scope=%s revisions=%s)", scope, revision_ids)
    publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    return {"scope": scope, "revisions": [revision.to_dict() for revision in revisions]}


async def _skill_archived(state: Any, params: JsonObject) -> JsonObject:
    return await _SKILL_READ_WORKERS.run(_read_archived, state, params)


def _read_archived(state: Any, params: JsonObject) -> JsonObject:
    """Return the archived packages of one writable home, newest first."""
    _reject_unsupported(params, rpc_request_fields("skill.archived"), "skill.archived")
    scope = _validated_scope(state, params)
    try:
        archived = state.runtime.skill_authoring.archived(_scope_root(state, scope))
    except (SkillAuthoringError, OSError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    return {"scope": scope, "archived": [entry.to_dict() for entry in archived]}


async def _skill_restore(state: Any, params: JsonObject) -> JsonObject:
    writer = _writer()
    _reject_unsupported(params, rpc_request_fields("skill.restore"), "skill.restore")
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    archive_id = _required_string(params, "archive_id")
    return await _write(
        state,
        scope,
        lambda root: state.runtime.skill_authoring.restore(root, archive_id, writer=writer),
    )


async def _skill_purge(state: Any, params: JsonObject) -> JsonObject:
    """Permanently delete one archived package; no registry sees the archive."""
    _reject_unsupported(params, rpc_request_fields("skill.purge"), "skill.purge")
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    archive_id = _required_string(params, "archive_id")
    try:
        purged = await _SKILL_READ_WORKERS.run(
            state.runtime.skill_authoring.purge, _scope_root(state, scope), archive_id
        )
    except (SkillAuthoringError, OSError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    return {"scope": scope, "purged": purged.to_dict()}


async def _skill_write_file(state: Any, params: JsonObject) -> JsonObject:
    writer = _writer()
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    name = _required_string(params, "name")
    path = _required_string(params, "path")
    content = params.get("content")
    if not isinstance(content, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.content must be a string")
    return await _write(
        state,
        scope,
        lambda root: state.runtime.skill_authoring.write_file(
            root, name, path, content, writer=writer
        ),
    )


async def _skill_remove_file(state: Any, params: JsonObject) -> JsonObject:
    writer = _writer()
    scope = await _SKILL_READ_WORKERS.run(_validated_scope, state, params)
    name = _required_string(params, "name")
    path = _required_string(params, "path")
    return await _write(
        state,
        scope,
        lambda root: state.runtime.skill_authoring.remove_file(root, name, path, writer=writer),
    )


def _package_binding(params: JsonObject) -> dict[str, str]:
    if "expected_incarnation" in params:
        return {"expected_incarnation": _required_string(params, "expected_incarnation")}
    return {}


async def _skill_inspect(state: Any, params: JsonObject) -> JsonObject:
    entry_id = _required_string(params, "id")
    try:
        return cast(
            JsonObject,
            await _SKILL_READ_WORKERS.run(
                state.runtime.inspect_skill, entry_id, **_package_binding(params)
            ),
        )
    except AgentNotFoundError as exc:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


async def _skill_inventory(state: Any, params: JsonObject) -> JsonObject:
    """Return every Skill from every source with status/share/owner annotations.

    Usage is included by default for existing callers. Interactive catalogs can
    omit it and request ``skill.usage`` separately, without waiting for Statistics.
    """
    _reject_unsupported(params, rpc_request_fields("skill.inventory"), "skill.inventory")
    include_usage = _required_bool(params, "include_usage") if "include_usage" in params else True
    inventory = dict(await _inventory_read(state))
    if not include_usage:
        inventory.pop("_creations", None)
        return inventory
    # The scan is shared by concurrent readers, but usage annotations belong to
    # this response and must not leak into a reader that omitted Statistics.
    try:
        usage = await statistics_service(state).skill_package_usage_async(
            restored_names=_restored_names(inventory)
        )
    except Exception as exc:  # Skill use only annotates the inventory.
        _LOGGER.warning("Skill use is unavailable for the Skill inventory: %s", exc)
    else:
        rows = await _SKILL_READ_WORKERS.run(_usage_rows, inventory, usage)
        inventory["skills"] = [
            {**entry, **row} for entry, row in zip(inventory["skills"], rows, strict=True)
        ]
    inventory.pop("_creations", None)
    return inventory


async def _inventory_read(state: Any) -> JsonObject:
    """Return a scan that began after this request or after the last server event.

    A request joins the running scan while no server event happened since it
    began; otherwise it waits for the one follow-up scan that every later
    request shares, so scans never queue up behind each other. Results are
    never cached after completion: opening the catalog again still sees
    filesystem edits. A cancelled caller leaves other readers' scan intact and
    waits for it, since inventory reads may record initial Skill history.
    """
    scans: SharedRefresh[JsonObject] | None = getattr(state, "_skill_inventory_scans", None)
    if scans is None:
        scans = SharedRefresh(
            lambda: _SKILL_READ_WORKERS.run(state.runtime.skill_inventory),
            name="skill-inventory",
            start_mark=lambda: state.event_bus.last_sequence,
        )
        state._skill_inventory_scans = scans
    return await scans.run(current_mark=state.event_bus.last_sequence)


async def _skill_usage(state: Any, params: JsonObject) -> JsonObject:
    """Return use projected onto the current packages, without exposing Session rows."""
    _reject_unsupported(params, rpc_request_fields("skill.usage"), "skill.usage")
    overview = _optional_bool(params, "include_overview", default=False)
    inventory = await _inventory_read(state)
    usage = await statistics_service(state).skill_package_usage_async(
        restored_names=_restored_names(inventory)
    )
    rows = await _SKILL_READ_WORKERS.run(_usage_rows, inventory, usage, overview=overview)
    return {"usage": rows}


def _restored_names(inventory: JsonObject) -> frozenset[str]:
    creations = inventory.get("_creations", {})
    return frozenset(
        name
        for entry in inventory["skills"]
        if creations.get(entry["id"], {}).get("archived_periods")
        for name in (entry["name"], entry["package"]["name"])
    )


def _usage_rows(
    inventory: JsonObject, usage: Sequence[SkillActivationUse], *, overview: bool = False
) -> list[JsonObject]:
    """Count distinct Sessions for the exact package, with conservative legacy use.

    Unqualified historical rows retain the former name/ownership projection.
    Qualified rows follow their recorded package even if its grants changed.
    A Session that has both kinds contributes only once to one package.
    """
    entries: list[JsonObject] = inventory["skills"]
    private_owners: dict[str, set[str]] = {}
    private_users: dict[str, set[str]] = {}
    for entry in entries:
        owner = entry.get("owner_id")
        if owner:
            private_owners.setdefault(entry["name"], set()).add(owner)
            private_users.setdefault(entry["name"], set()).update(
                {owner, *(entry.get("shared_with") or ())}
            )
    by_name: dict[str, list[SkillActivationUse]] = {}
    by_package: dict[SkillPackageRef, list[SkillActivationUse]] = {}
    for use in usage:
        if use.package is None:
            by_name.setdefault(use.name, []).append(use)
        else:
            by_package.setdefault(use.package, []).append(use)
    creations: dict[str, JsonObject] = inventory.get("_creations", {})
    now = utc_now_timestamp()
    since = format_canonical_timestamp(parse_canonical_timestamp(now) - timedelta(days=30))
    rows: list[JsonObject] = []
    for entry in entries:
        name = entry["name"]
        owner = entry.get("owner_id")
        if owner:
            users = {owner} | (set(entry.get("shared_with") or ()) - private_owners[name])
            uses = [use for use in by_name.get(name, ()) if use.agent_id in users]
        else:
            excluded = private_users.get(name, set())
            uses = [use for use in by_name.get(name, ()) if use.agent_id not in excluded]
        if entry.get("package") is not None:
            package = SkillPackageRef.from_dict(entry["package"])
            uses.extend(by_package.get(package, ()))
        creation = creations.get(entry["id"], {})
        created_at = creation.get("created_at")
        periods = creation.get("archived_periods", ())
        if created_at or periods:
            uses = [
                use
                for use in uses
                if (not created_at or created_at <= use.last_activated)
                and not any(left <= use.last_activated < right for left, right in periods)
            ]
        row: JsonObject = {
            "id": entry["id"],
            "uses": len({use.session_key for use in uses}),
            "last_used_at": max((use.last_activated for use in uses), default=None),
        }
        rows.append(row)
        if not overview:
            continue
        row["created_30d"] = bool(created_at and since <= created_at < now)
        row["uses_30d"] = len(
            {use.session_key for use in uses if since <= use.last_activated < now}
        )
        row["reused"] = None
        if (
            created_at
            and creation.get("session_id")
            and entry["created_by"] in ("agent", "reflection")
        ):
            row["reused"] = _reused_by_another_session(
                creation,
                [
                    use
                    for use in uses
                    if use.package is not None and created_at < use.last_activated < now
                ],
            )
    return rows


def _reused_by_another_session(
    creation: JsonObject, uses: Sequence[SkillActivationUse]
) -> bool | None:
    """A shared short id alone cannot establish that a Session was the creator."""
    if len({use.session_key for use in uses}) > 1:
        return True
    generation = creation.get("session_generation_id")
    ambiguous = False
    for use in uses:
        if generation and use.session_generation_id:
            if generation != use.session_generation_id:
                return True
        elif use.session_id and use.session_id != creation["session_id"]:
            return True
        else:
            ambiguous = True
    return None if ambiguous else False


def _required_bool(params: JsonObject, key: str) -> bool:
    value = params.get(key)
    if not isinstance(value, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{key} must be a boolean")
    return value


async def _skill_set_disabled(state: Any, params: JsonObject) -> JsonObject:
    """Turn one inventoried Skill package off, or on again (``id`` from the inventory)."""
    entry_id = _required_string(params, "id")
    disabled = _required_bool(params, "disabled")
    try:
        result = await _SKILL_READ_WORKERS.run(
            partial(
                state.runtime.set_skill_package_disabled,
                entry_id,
                disabled=disabled,
                **_package_binding(params),
            )
        )
    except AgentNotFoundError as exc:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise RpcError(RPC_ERROR_SKILL_NOT_FOUND, str(exc)) from exc
    except (SkillPolicyError, ProjectError) as exc:
        # An unreadable or invalid policy document is refused rather than
        # overwritten; report it as an expected domain failure.
        raise RpcError(RPC_ERROR_DOMAIN, str(exc)) from exc
    if result["project_id"] is None:
        await state.runtime.reload_skills_async()
    else:
        publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
    publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    return cast(JsonObject, result)


async def _skill_share(state: Any, params: JsonObject) -> JsonObject:
    result = await _SKILL_READ_WORKERS.run(_share_skill_policy, state, params)
    state.runtime.invalidate_agent_skills(None)
    publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    return result


def _share_skill_policy(state: Any, params: JsonObject) -> JsonObject:
    """Share or unshare one Identity Agent's private Skill with specific Agents."""
    agent_id = _required_string(params, "agent_id")
    if not is_valid_agent_id(agent_id):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"invalid agent id: {agent_id!r}")
    if not state.runtime.agents.exists(agent_id):
        raise RpcError(
            RPC_ERROR_AGENT_NOT_FOUND,
            f"unknown agent: {agent_id!r} (sharing is identity-agent-only)",
        )
    name = _required_string(params, "name")
    shared = _required_bool(params, "shared")
    if not state.runtime.agent_owns_private_skill(agent_id, name):
        raise RpcError(
            RPC_ERROR_SKILL_NOT_FOUND,
            f"agent {agent_id!r} owns no private skill named {name!r}",
        )
    receivers: list[str] = []
    if shared:
        raw_receivers = params.get("receivers", [])
        if not isinstance(raw_receivers, list):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "params.receivers must be a list of agent ids"
            )
        for receiver_id in raw_receivers:
            if not isinstance(receiver_id, str) or not is_valid_agent_id(receiver_id):
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    f"invalid receiver agent id: {receiver_id!r}",
                )
            if receiver_id == agent_id:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "an agent cannot share a skill with itself",
                )
            if not state.runtime.agents.exists(receiver_id):
                raise RpcError(
                    RPC_ERROR_AGENT_NOT_FOUND,
                    f"unknown receiver agent: {receiver_id!r}",
                )
            receivers.append(receiver_id)
        if not receivers:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "at least one receiver agent is required to share a skill",
            )
    try:
        with ExitStack() as bindings:
            if "expected_incarnations" in params:
                expected = params["expected_incarnations"]
                # The UI also guards the receiver removed by a switch-off.
                if not isinstance(expected, dict) or not {agent_id, *receivers} <= expected.keys():
                    raise RpcError(
                        RPC_ERROR_INVALID_REQUEST,
                        "expected_incarnations must identify the owner and each receiver",
                    )
                for target, stamp in expected.items():
                    bindings.enter_context(
                        agent_profile_guard(
                            state.runtime.agents,
                            target,
                            {"expected_incarnation": stamp},
                        )
                    )
            state.runtime.skill_policy.set_shared(
                agent_id, name, shared=shared, receivers=receivers
            )
    except AgentNotFoundError as exc:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, str(exc)) from exc
    except SkillPolicyError as exc:
        raise RpcError(RPC_ERROR_DOMAIN, str(exc)) from exc
    return {"agent_id": agent_id, "name": name, "shared": shared, "receivers": receivers}


def _serialized_skill_mutation(
    handler: MutationHandler, *, references_agents: bool = False
) -> MutationHandler:
    mutate = serialized_mutation(handler, lock_attribute="_skill_mutation_lock")

    async def run(state: Any, params: JsonObject) -> JsonObject:
        scope = params.get("scope")
        if references_agents or (isinstance(scope, str) and scope.startswith(_AGENT_SCOPE_PREFIX)):
            # Admission must precede scope validation and remain held through
            # publication, including settlement after caller cancellation.
            async with _agent_reference_lock(state):
                return await mutate(state, params)
        return await mutate(state, params)

    return run


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the skill mutation RPC handlers."""
    return {
        "skill.read": _skill_read,
        "skill.create": _serialized_skill_mutation(_skill_create),
        "skill.install": _serialized_skill_mutation(_skill_install),
        "skill.install_cli": _skill_install_cli,
        "skill.update": _serialized_skill_mutation(_skill_update),
        "skill.delete": _serialized_skill_mutation(_skill_delete),
        "skill.write_file": _serialized_skill_mutation(_skill_write_file),
        "skill.remove_file": _serialized_skill_mutation(_skill_remove_file),
        "skill.set_pinned": _serialized_skill_mutation(_skill_set_pinned),
        "skill.history": _skill_history,
        "skill.activity": _skill_activity,
        "skill.revert": _serialized_skill_mutation(_skill_revert, references_agents=True),
        "skill.archived": _skill_archived,
        "skill.restore": _serialized_skill_mutation(_skill_restore),
        "skill.purge": _serialized_skill_mutation(_skill_purge),
        "skill.inventory": _skill_inventory,
        "skill.usage": _skill_usage,
        "skill.inspect": _skill_inspect,
        "skill.set_disabled": _serialized_skill_mutation(
            _skill_set_disabled, references_agents=True
        ),
        "skill.share": _serialized_skill_mutation(_skill_share, references_agents=True),
    }
