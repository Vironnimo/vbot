"""Capture live Prompt contributions and Workspace expansions for one prompt epoch."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from core.prompts._formatting import _channel_line
from core.prompts._render_inputs import PromptRender
from core.prompts._templates import capture_workspace_includes
from core.prompts._types import CHANNEL_LIST_PRODUCER, CORE_CHANNELS_BLOCK_ID
from core.prompts.blocks import (
    BlockCatalog,
    BlockDefinition,
    BlockProducer,
    RenderedBlock,
    ResolvedBlock,
    editable_block_template,
    render_dynamic_block,
    resolve_block_text,
)

# Names the Channels ``core:channels`` lists when a change is told entry by entry:
# "{title} changed since your System Prompt listed them."
CHANNEL_CATALOG_TITLE = "Your configured channels"


def channel_producer(catalog: BlockCatalog) -> BlockProducer:
    """Render the very same entries as the block snapshot and its change notes."""
    text = "\n".join(line for _, line in catalog.entries)
    return lambda _context: text


def contribution_ids(
    contributed: Sequence[BlockDefinition],
    request_blocks: Sequence[BlockDefinition],
) -> set[str]:
    """The same membership selects the blocks to capture and replace at assembly."""
    return {
        CORE_CHANNELS_BLOCK_ID,
        *(definition.id for definition in contributed),
        *(definition.id for definition in request_blocks),
    }


def capture_epoch_blocks(
    render: PromptRender,
    resolved: Sequence[ResolvedBlock],
    dynamic_ids: set[str],
    *,
    block_ids: Collection[str] | None,
    skip: Collection[str],
    static_contributions_only: bool,
    workspace_includes: dict[str, str] | None,
    failed_blocks: set[str] | None,
) -> dict[str, RenderedBlock]:
    """Capture the selected live blocks and separately expand active Workspace includes."""
    context = render.context
    agent = context.agent
    owner_activity = render.owner_activity
    producers = render.producers
    overrides = render.overrides
    rendered: dict[str, RenderedBlock] = {}
    replacements: Mapping[str, str] | None = None
    if workspace_includes is not None:
        for block in resolved:
            definition = block.definition
            if (
                block.enabled
                and definition.id not in dynamic_ids
                and definition.kind == "text"
                and definition.render is None
                and owner_activity.is_owner_active(definition.owner, agent)
            ):
                template = editable_block_template(definition, context, overrides, producers)
                capture_workspace_includes(template, context, workspace_includes)
    for block in resolved:
        definition = block.definition
        if (
            definition.id not in dynamic_ids
            or (
                static_contributions_only
                and (definition.render is not None or definition.id == CORE_CHANNELS_BLOCK_ID)
            )
            or not block.enabled
            or definition.id in skip
            or (block_ids is not None and definition.id not in block_ids)
            or not owner_activity.is_owner_active(definition.owner, agent)
        ):
            continue
        if definition.render is None:
            if replacements is None:
                replacements = render.replacements()
            catalog = None
            if definition.id == CORE_CHANNELS_BLOCK_ID:
                catalog = _channel_catalog(definition, render)
                producers[CHANNEL_LIST_PRODUCER] = channel_producer(catalog)
            text = resolve_block_text(
                block,
                context,
                override_resolver=overrides,
                producers=producers,
                replacements=replacements,
            )
            rendered[definition.id] = RenderedBlock(text, catalog)
            continue
        value = render_dynamic_block(definition, context)
        if value is not None:
            rendered[definition.id] = value
        elif failed_blocks is not None:
            failed_blocks.add(definition.id)
    return rendered


def _channel_catalog(definition: BlockDefinition, render: PromptRender) -> BlockCatalog:
    """The Channels listed by this block, framed by its own text."""
    override = render.overrides(definition, render.context.scope)
    return BlockCatalog(
        title=CHANNEL_CATALOG_TITLE,
        entries=tuple((channel.id, _channel_line(channel)) for channel in render.channels()),
        frame=override if override is not None else definition.default_text or "",
    )
