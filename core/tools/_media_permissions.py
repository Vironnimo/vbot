"""Select and authorize the output directory for image, video and music generation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from core.permissions import PermissionDenied
from core.tools._image_inputs import UnusableImageError, preflight_image_paths
from core.tools._permission_preflight import authorize_accesses
from core.tools._tool_context import ToolContext
from core.tools.arguments import optional_string
from core.tools.contracts import JsonObject, ToolContractError
from core.utils.workers import OwnerWorkerPools

_OUTPUT_CHECKS = OwnerWorkerPools[Path](name="media_output_permission", max_workers=1)
# Rechecks run inside the input and output workers' admission guards, so they
# cannot share their capacity with either operation.
authorize_media_accesses = partial(
    authorize_accesses,
    path_workers=OwnerWorkerPools[Path](name="media_path_permission", max_workers=1),
)


@dataclass(frozen=True, slots=True)
class MediaOutput:
    """Keep the lexical target for video recovery and the checked directory for writing."""

    target: Path
    directory: Path
    explicit: bool
    before_write: Callable[[Path], Awaitable[None]]


def _output_root(context: ToolContext, arguments: JsonObject, default_name: str) -> str | Path:
    explicit = optional_string(arguments.get("output_dir"), field_name="output_dir")
    if explicit:
        return explicit
    base = context.workspace if context.project_id is None else context.effective_cwd
    return base / default_name


async def preflight_generation(
    context: ToolContext, arguments: JsonObject, *, default_name: str
) -> None:
    prompt = arguments.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return
    output = _output_root(context, arguments, default_name)
    paths: list[str] = []
    try:
        if "source_images" in arguments:
            paths.extend(preflight_image_paths(arguments["source_images"], "source_images"))
        for name in ("first_frame", "last_frame"):
            if arguments.get(name) is not None:
                paths.extend(preflight_image_paths([arguments[name]], name))
    except UnusableImageError:
        return
    await authorize_media_accesses(
        context,
        [(output, "write", {}), *((path, "read", {}) for path in paths)],
        (),
        arguments=arguments,
    )


async def prepare_media_output(
    context: ToolContext, arguments: JsonObject, *, default_name: str
) -> MediaOutput:
    context.require_local_filesystem()
    root = _output_root(context, arguments, default_name)

    def prepare() -> MediaOutput:
        target = context.path_target(root, access="write")
        if isinstance(root, str):
            directory = context.resolve_path(root, access="write")
        else:
            refusal = context.permission_access.check_path(root, "write")
            if refusal is not None:
                raise PermissionDenied(refusal)
            directory = root
        return MediaOutput(
            target=target,
            directory=directory,
            explicit=isinstance(root, str),
            before_write=partial(check_generated_output, context, root),
        )

    return await _OUTPUT_CHECKS.for_owner(context.effective_cwd / root).run_guarded(
        context.revalidate_permissions, prepare
    )


async def check_generated_output(context: ToolContext, root: str | Path, path: Path) -> None:
    """Check a direct generated child against the call's fresh authority."""
    await _OUTPUT_CHECKS.for_owner(path).run_guarded(
        context.revalidate_permissions, _check_paths, context, root, path
    )


def _check_paths(context: ToolContext, root: str | Path, path: Path) -> None:
    target_root = context.path_target(root, access="write")
    target = target_root / path.name
    if target.resolve() != path.resolve():
        raise ToolContractError("The output folder changed while generation was running.")
    refusal = context.permissions.check_path(target, "write")
    if refusal is None:
        return
    if refusal.reason == "not_permitted" and context.permission_access.output_write_allowed(
        target, target_root
    ):
        return
    raise PermissionDenied(refusal)
