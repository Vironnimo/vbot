# Prompts

`core/prompts/` assembles the System Prompt deterministically from ordered, gated blocks. It also validates block edits and supplies the same rendering path to Chat and preview.

## Overview

- `SystemPromptManager` in `prompts.py` is the Chat and RPC boundary. `blocks.py` assembles blocks, `_block_types.py` defines their contract, `_render_inputs.py` supplies variables, catalogs and owner gates, and `_catalog.py` resolves editable scopes and overrides.
- Agents supply the custom-prompt flag and Workspace. Storage persists layouts, overrides and fragments (`storage/prompt-files.md`). The WebUI edits through RPC. Keep block behavior, gate decisions and ordering in Prompts.
- Memory supplies its block and the default renderer when none is injected. Tools, Skills and Channels supply catalogs. Runtime passes Tool and Extension contributions to the manager. The Tools domain owns access and execution. Chat sends the assembled System Prompt as a whole and omits it when empty.
- `briefs.py` composes learning-Run inputs separately from the System Prompt (`prompts/learning-briefs.md`).

## Terms

### Prompt Block
One ordered, gated piece of the System Prompt with a stable id, owner and content kind (Data Model). A prompt fragment is a bundled resource that can supply a block's default text.

### Block Layout
The order and enablement of blocks in a scope, separate from their definitions and text (Assembly Pipeline, `storage/prompt-files.md` -> Block persistence).

### Block Owner
The condition for a block to be active for the receiving Agent (`prompts/core-blocks.md` -> Owner gates). Distinct from the Source prefix.

### Source prefix
The namespace identifying where a block comes from (`prompts/block-editing-and-preview.md`).

### Producer
A named function that supplies part of a text block, such as a Tool or Skill catalog (`prompts/core-blocks.md` -> Producers). A dynamic renderer supplies a whole block.

## Data Model

A `BlockDefinition` has a qualified `<source>:<slug>` id. The Source prefix is open-ended. An id without the separator is invalid. Each block supplies exactly one of `default_text` or `render`. Only static `text` blocks are editable. Dynamic blocks and `data` blocks bypass overrides. Data enters the prompt verbatim, even when it contains marker syntax.

A static block with `requires_generated` renders empty if its required Producer yields nothing. An opt-in block (`default_enabled=False`) stays off when added to an older layout. Empty layouts use bundled defaults. To disable all blocks, explicitly disable them in the layout (`prompts/block-editing-and-preview.md`).

## Assembly Pipeline

`assemble_system_prompt` must produce identical output from identical inputs to preserve the prompt cache.

1. Collect core, Memory and data definitions before contributed, request-local and custom definitions. First definition per id wins. Log collisions with both sources.
2. Resolve the layout. Keep explicit order and enablement. Ignore entries without a definition. Append omitted definitions in `default_rank` and id order without disturbing the user's order.
3. Render only enabled blocks with an active owner. Delegate the owner gate to `OwnerActivity`. Isolate renderer failures to the affected block. Pinned contributions use their captured membership, position and text even if the contributor disappears.
4. For editable text, the manager tries the Agent override, then the default-scope override, then the owner's default. The store supplies individual reads. Use `expand_block_template` once on the author-controlled template, resolving `{generated:...}`, `{include:...}` and Runtime variables in the same pass. Missing Producers and unreadable includes fail softly. Never rescan inserted values. A Memory entry or Skill description must not turn into another file read or variable expansion.
5. Trim each result, drop empty blocks and join survivors with exactly one blank line.

Chat builds per request using prompt-epoch snapshots for SOUL, Working Project Context, Memory, Workspace-less Agent body, Skill catalog, Workspace includes and contributed or temporary blocks. Compaction and soft compaction can refresh the snapshots. Preserve scope checks when reusing them. Mid-epoch catalog and block changes have explicit announcement rules. A file edit alone does not imply a System Reminder (`prompts/adding-a-pinned-input.md`, `chat/request-building.md`).

## Interfaces

- `build_system_prompt_async`, `provider_tool_definitions_async` and `render_working_project_context_async` run reads, expansion and schema generation on the dedicated four-worker pool. Use these entry points on the Event Loop.
- `SystemPromptManager.build_system_prompt` selects the Agent scope only when `custom_system_prompt_enabled` is true. Explicit preview scopes must belong to the target Agent or use an applicable shared scope. Preview uses live inputs without persisting Session pins (`prompts/block-editing-and-preview.md` -> Preview).
- `render_dynamic_blocks` supplies Chat's snapshots and change checks. Preserve the distinction between a valid empty render and a failed render. Reloads update live contributions, Extension membership and the Skill registry without rewriting an existing pin (`prompts/adding-a-pinned-input.md` -> Dynamic block catalogs).
- `BlockRenderContext` provides role and Tool availability, never conversation messages. Message-dependent content belongs in the Extension `context` hook (`extensions/capabilities.md`).
- `provider_tool_definitions` uses `resolve_tool_access` with the Agent policy and applicable Session Grants (GLOSSARY -> Session Grant). Tool presence never comes from the Skill catalog. `core:tools` and `core:tools_list` change guidance only. With request definitions, Tool gates use those names plus On-demand Tools, without live readiness checks (`prompts/core-blocks.md` -> Owner gates).
- `render_prompt_file` in `_templates.py`, exported by `blocks.py`, reads Workspace includes, SOUL and Project instruction files. Memory uses its own renderer (`memory.md`).

## Conventions

- Consume Agent, Tool, Skill, Channel and Storage shapes through Protocols. Contribute plain `BlockDefinition` objects through Runtime.
- Bundled defaults use English Markdown resources. This is the agreed Model-facing language regardless of the WebUI locale.

## Constraints & Gotchas

- Only safe flat filenames under the Agent's Workspace are valid includes. An empty Workspace skips every include. Resolving `Path("")` would read the server's current directory (`prompts/prompt-files.md`).
- Personal SOUL and Memory require an Identity Workspace. Shared Working Project Memory can also appear for Workspace-less Agents. Chat, Compaction and preview respect both Agent and Project switches independently of Tool access (`memory.md` -> Modes and gating).
- When extending `build_system_prompt`, search `tests/` and `scripts/` for prompt-manager doubles with explicit signatures, including async entry points. Update them together. Chat doubles also need `render_dynamic_blocks`. A mismatched keyword fails only at runtime.

## Agent-facing text

This domain owns the System Prompt framing and notices `core/prompts/` renders (such as `SOUL_FRAMING`, `FILE_READ_HINT`, `FILE_TOO_LARGE_NOTICE` and `identity_runtime.md`), the Reflection and `/learn` brief fragments, and guidance sentences it renders for other domains. Before you change, add or delete a sentence of them, read `prompts/agent-facing-text.md`: it records why each sentence exists. Update its row for every sentence you change and add one for every sentence you add.

## References

Read these only when your task matches - not by default.

- Choosing how to inform the Model through System Prompt blocks or System Reminders -> `model-communication.md`
- Adding or changing a pinned prompt-epoch input, `pinned_context.py`, the `render_*` snapshot methods or a `BlockCatalog` -> `prompts/adding-a-pinned-input.md`
- Changing owner gates, Tool visibility, what a core, memory or data block renders, which scope's fragment a core text block reads (`core:runtime`, `core:soul`, `core:working_project`, `core:channels`, ...), the Runtime variables, the Producers or the bundled layout -> `prompts/core-blocks.md`
- Changing Tool, Extension, app profile or temporary Session blocks (On-demand Tools, `tool:load_tools`, `tool:subagent` and its delegation target checks, `tool:bash`, `prompt_blocks`, `block_details`) -> `prompts/contributed-blocks.md`
- Changing include, SOUL or Project file reads (`render_prompt_file`, `render_project_files`, size cap, notices) -> `prompts/prompt-files.md`
- Changing layouts, scope inheritance, `prompt.*` RPCs (block edit/layout, `user:` blocks, scopes) or `prompt.preview` -> `prompts/block-editing-and-preview.md`
- Changing Reflection, `/learn` or Librarian briefs or `BRIEF_FRAGMENT_NAMES` -> `prompts/learning-briefs.md`
