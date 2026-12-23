"""Collect Extension declarations through the public registration facade."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from core.extensions._declarations import (
    ChannelPlatformDeclaration,
    CommandDeclaration,
    CommandHandler,
    ExtensionDeclarations,
    HookHandler,
    LifecycleHandler,
    PageDeclaration,
    PromptBlockDeclaration,
    ProviderDeclaration,
    RecallBackendDeclaration,
    ResourceDeclaration,
    ServiceDeclaration,
    SessionPromptBlockDeclaration,
    SessionRuntimeDeclaration,
    ShellReviewerDeclaration,
    ToolDeclaration,
    ToolFamilyDeclaration,
    _is_page_id,
)
from core.extensions._service_exports import description_text, local_name, parameter_schema
from core.extensions.app_chats import AppChatDeclaration
from core.extensions.contributions import parse_contribution, validate_icon
from core.extensions.interactions import (
    InteractionHandlerDeclaration,
)
from core.extensions.operations import ExtensionOperations
from core.extensions.settings_schema import parse_settings_fields

# A Tool name (the Tools-domain name rule), optionally ending in ``*`` for a prefix.
_REQUIRED_TOOL_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}\*?$")


_SOURCE_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")


class ExtensionAPI:
    """Registration facade passed into an extension's ``register(api)``.

    Every call only *collects a declaration* onto the extension's record;
    nothing goes live until the loader's apply phase runs after all extensions
    have registered. ``config`` is the per-extension settings **snapshot** taken
    at register time (empty dict by default) — for structural decisions inside
    ``register()``. ``logger`` is a ``vbot.extensions.<name>`` logger.

    ``config_provider`` and ``credential_resolver`` (both already bound to this
    extension) back the **live** per-call reads :meth:`get_config` /
    :meth:`resolve_credential`, so values and secrets set through the settings
    UI take effect without a restart. Both default to ``None`` for standalone
    construction (tests), in which case the live reads fall back to the snapshot
    / an empty string.
    """

    config: dict[str, Any]
    logger: logging.Logger
    operations: ExtensionOperations

    def __init__(
        self,
        extension_name: str,
        declarations: ExtensionDeclarations,
        *,
        config: dict[str, Any],
        logger: Any,
        config_provider: Callable[[], dict[str, Any]] | None = None,
        credential_resolver: Callable[[str], str] | None = None,
    ) -> None:
        self._extension_name = extension_name
        self._declarations = declarations
        self.config = deepcopy(config)
        self.logger = logger
        self._config_provider = config_provider
        self._credential_resolver = credential_resolver
        self.operations = ExtensionOperations(extension_name)
        declarations.operations = self.operations

    def register_settings(self, fields: list[Any]) -> None:
        """Declare this extension's settings schema (see :mod:`settings_schema`).

        Validates *fields* through :func:`parse_settings_fields` (a violation
        raises ``ValueError`` naming the bad field, failing the extension) and
        stores the parsed schema on the declarations. Calling it twice raises
        ``ValueError`` — an extension declares exactly one schema.
        """
        if self._declarations.settings_schema is not None:
            raise ValueError("settings schema already declared")
        self._declarations.settings_schema = parse_settings_fields(fields)

    def register_resource(
        self,
        name: str,
        *,
        description: str = "",
        scope_schema: dict[str, Any] | None = None,
    ) -> None:
        """Export an invalidation resource under ``extension:<owner>:<name>``."""
        name = local_name(name)
        if any(item.name == name for item in self._declarations.resources):
            raise ValueError(f"Resource already declared: {name}")
        self._declarations.resources.append(
            ResourceDeclaration(
                name,
                description_text(description),
                parameter_schema(scope_schema) if scope_schema is not None else None,
            )
        )

    def register_service(
        self,
        name: str,
        kind: str,
        parameters: dict[str, Any],
        handler: Callable[[dict[str, Any]], Any] | Callable[[dict[str, Any], str], Any],
        *,
        resources: Sequence[str] = (),
        description: str = "",
        with_caller: bool = False,
    ) -> None:
        """Export a Service. With caller binding, pass the calling Extension name after params."""
        name = local_name(name)
        if kind not in {"query", "execute"} or not callable(handler):
            raise ValueError("Service requires query/execute kind and a callable handler")
        if not isinstance(with_caller, bool):
            raise ValueError("Service with_caller must be a boolean")
        if any(item.name == name for item in self._declarations.services):
            raise ValueError(f"Service already declared: {name}")
        if isinstance(resources, str):
            raise ValueError("Service resources must be a sequence of local resource names")
        names = tuple(dict.fromkeys(local_name(resource) for resource in resources))
        self._declarations.services.append(
            ServiceDeclaration(
                name,
                "query" if kind == "query" else "execute",
                parameter_schema(parameters),
                handler,
                names,
                description_text(description),
                with_caller,
            )
        )

    def get_config(self) -> dict[str, Any]:
        """Return the extension's config, read **live** per call (fresh dict).

        Unlike :attr:`config` (the register-time snapshot), this reflects a
        config change persisted through the settings UI without a restart. Falls
        back to a copy of the snapshot when no live provider is wired.
        """
        if self._config_provider is None:
            return deepcopy(self.config)
        return self._config_provider()

    def on_config_change(self, handler: Callable[[dict[str, Any], dict[str, Any]], Any]) -> None:
        """Observe a persisted live config change as (previous, current).

        Both arguments are detached, non-secret config objects. Startup handles
        initial configuration and reloads; this callback needs no polling.
        """
        if not callable(handler):
            raise ValueError("Config change handler must be callable")
        self._declarations.config_change.append(handler)

    def resolve_credential(self, key: str) -> str:
        """Resolve one credential **live** per call (process env, then the Secret Store).

        Returns ``""`` when no resolver is wired (standalone construction).
        """
        if self._credential_resolver is None:
            return ""
        return self._credential_resolver(key)

    def on(self, event: str, handler: HookHandler) -> None:
        """Declare a hook handler for *event*. Called as ``handler(ctx, **payload)``."""
        self._declarations.hooks[event].append(handler)

    def register_shell_reviewer(
        self, handler: Callable[..., Any], *, active: Callable[[], bool]
    ) -> None:
        """Review prepared shell calls with fail-closed, owner-bound dispatch.

        ``active`` reads live activation. An active handler receives the calling
        ToolContext and a detached prepared request and returns an allow/ask
        judgment. It cannot modify the invocation or bypass Permission Rules.
        """
        if self._declarations.shell_reviewer is not None:
            raise ValueError("shell reviewer already declared")
        if not callable(handler) or not callable(active):
            raise ValueError("shell reviewer and activation must be callable")
        self._declarations.shell_reviewer = ShellReviewerDeclaration(handler, active)

    def register_tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: Callable[..., Any],
        *,
        summary: str | None = None,
        internal: bool = False,
        catalog_visible: bool = True,
        requires_opt_in: bool = False,
        constraints: Sequence[str] = (),
        display: Any = None,
        ready: Callable[[], bool] | None = None,
        readiness_hint: str | None = None,
        result_schema: dict[str, Any] | None = None,
        parallel_safe: bool = True,
        open_input_schema: bool = False,
        unadvertised_parameters: dict[str, Any] | None = None,
        argument_normalizer: Callable[[Any], Any] | None = None,
        family: str | None = None,
        announce_changes: Sequence[str] = (),
        secret_sinks: Mapping[str, str] | None = None,
    ) -> None:
        """Declare an agent tool, mirroring ``ToolRegistry.register``.

        Only collects the declaration; the runtime applies it into the live
        ``ToolRegistry`` after the last built-in tool is registered. A name
        that collides with a built-in or another extension's tool is skipped
        and diagnosed on this extension's record — extensions never override
        an existing tool.

        Use ``constraints=("local_working_directory",)`` if the handler requires a server
        working directory. SSH Sessions omit that Tool and refuse its calls.
        A single string is treated as one constraint.
        ``family`` references an Extension-local id declared through
        :meth:`register_tool_family`. ``ready`` is an optional zero-arg readiness
        predicate (cheap, I/O-free):
        a not-ready tool stays registered but is hidden from the System Prompt,
        the provider tool definitions, and the tool picker until it is ready
        (e.g. once the extension's credential is set). ``None`` means always
        ready. ``readiness_hint`` is optional English text explaining that
        precondition, surfaced by the ``tool.list`` RPC. ``summary`` is an
        optional one-sentence, Model-facing text that lists the Tool where its
        full definition is not shown (an Agent loading Tools on demand); without
        it, the description's first sentence is used. ``announce_changes``
        names the parts of the definition (``description``, ``parameters`` or
        ``parameters.<name>``) whose change reaches a Session that already
        knows the Tool; any other change waits for its next prompt epoch.
        ``secret_sinks`` maps top-level argument names to a sink class
        (``external_tools``, ``typing``, ``files``, ``terminal``): there, Secret
        references the Agent may use become their values before the handler runs
        (since API version 17). ``requires_opt_in`` grants and withholds
        nothing: an Agent whose policy covers all Tools has every Tool. It only
        tells the one-time migration of such policies that the Tool needed an
        explicit grant before.
        """
        self._declarations.tools.append(
            ToolDeclaration(
                name=name,
                description=description,
                parameters=parameters,
                handler=handler,
                summary=summary,
                internal=internal,
                catalog_visible=catalog_visible,
                requires_opt_in=requires_opt_in,
                constraints=(constraints,) if isinstance(constraints, str) else tuple(constraints),
                display=display,
                ready=ready,
                readiness_hint=readiness_hint,
                result_schema=result_schema,
                parallel_safe=parallel_safe,
                open_input_schema=open_input_schema,
                unadvertised_parameters=unadvertised_parameters,
                argument_normalizer=argument_normalizer,
                family=family,
                announce_changes=tuple(announce_changes),
                secret_sinks=dict(secret_sinks) if secret_sinks else None,
            )
        )

    def register_app_chat_profile(
        self,
        profile_id: str,
        *,
        name: str,
        instructions: str,
        tools: Sequence[str] = (),
        tool_settings: Mapping[str, Any] | None = None,
        permission_ceiling: Mapping[str, Any] | None = None,
        skills: Sequence[str] = (),
        prompt_blocks: Sequence[str] = ("core:tools", "core:system_reminders"),
        model: str = "",
    ) -> None:
        """Declare a lightweight Agent for conversations started in this Extension's pages."""
        profile = AppChatDeclaration.create(
            profile_id,
            name=name,
            instructions=instructions,
            tools=tools,
            tool_settings=tool_settings,
            permission_ceiling=permission_ceiling,
            skills=skills,
            prompt_blocks=prompt_blocks,
            model=model,
        )
        if profile.id in self._declarations.app_chat_profiles:
            raise ValueError(f"App chat profile already declared: {profile.id}")
        self._declarations.app_chat_profiles[profile.id] = profile

    def register_page(
        self,
        page_id: str,
        title: str,
        entry: str,
        *,
        icon: str | dict[str, Any] = "network",
        navigation: bool = True,
        services: Sequence[str] = (),
    ) -> None:
        """Declare one page whose asset remains under this Extension's root.

        ``icon`` names its main-menu icon, one of :data:`PAGE_ICONS`.
        """
        if not _is_page_id(page_id):
            raise ValueError("page_id must use lowercase letters, digits, hyphens, or underscores")
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            raise ValueError("page title must be a non-empty string up to 120 characters")
        entry_path = Path(entry) if isinstance(entry, str) else None
        if (
            entry_path is None
            or not entry.strip()
            or "\x00" in entry
            or entry.startswith(("/", "\\"))
            or ":" in entry
            or entry_path.is_absolute()
            or ".." in entry.replace("\\", "/").split("/")
            or entry_path.suffix.lower() != ".html"
        ):
            raise ValueError("page entry must be a relative HTML asset path")
        parsed_icon = validate_icon(icon)
        if not isinstance(navigation, bool):
            raise ValueError("page navigation must be a boolean")
        if (
            isinstance(services, str)
            or not isinstance(services, (list, tuple))
            or any(
                not isinstance(service, str) or not service.strip() or len(service) > 160
                for service in services
            )
        ):
            raise ValueError("page services must be a list of public service names")
        if any(item.page_id == page_id for item in self._declarations.pages):
            raise ValueError(f"page already declared: {page_id}")
        self._declarations.pages.append(
            PageDeclaration(page_id, title.strip(), entry, parsed_icon, navigation, tuple(services))
        )

    def register_contribution(self, contribution_id: str, **fields: Any) -> None:
        """Declare one native control or isolated view on a public UI surface."""
        declaration = parse_contribution(contribution_id, **fields)
        if any(item.id == declaration.id for item in self._declarations.contributions):
            raise ValueError(f"contribution already declared: {contribution_id}")
        self._declarations.contributions.append(declaration)

    def register_session_tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: Callable[..., Any],
        *,
        explicit_grant: bool = False,
        **kwargs: Any,
    ) -> None:
        """Declare a hidden Tool available only through an exact Session grant."""
        if not isinstance(explicit_grant, bool):
            raise ValueError("explicit_grant must be a boolean")
        self._declarations.tools.append(
            ToolDeclaration(
                name=name,
                description=description,
                parameters=parameters,
                handler=handler,
                catalog_visible=False,
                open_input_schema=True,
                session_scoped=True,
                activation="session_grant",
                explicit_grant=explicit_grant,
                **kwargs,
            )
        )

    def register_session_prompt_block(self, slug: str, *, render: Callable[..., str]) -> None:
        if not isinstance(slug, str) or not slug or not callable(render):
            raise ValueError("invalid session prompt block declaration")
        self._declarations.session_prompt_blocks.append(SessionPromptBlockDeclaration(slug, render))

    def register_session_runtime(
        self,
        *,
        before_request: Callable[..., Any],
        run_finished: Callable[..., Any],
        quiesce: Callable[..., Any],
        acknowledge_delivery: Callable[..., Any] | None = None,
        reconcile_tool_batch: Callable[..., Any] | None = None,
        before_tool_call: Callable[..., Any] | None = None,
        before_model_request: Callable[..., Any] | None = None,
        input_policy: Callable[..., Any] | None = None,
        resolve_draft: Callable[..., Any] | None = None,
    ) -> None:
        if self._declarations.session_runtime is not None:
            raise ValueError("session runtime already declared")
        if resolve_draft is not None and input_policy is None:
            raise ValueError("Session drafts require a Session input policy")
        if not all(callable(item) for item in (before_request, run_finished, quiesce)) or any(
            item is not None and not callable(item)
            for item in (
                acknowledge_delivery,
                reconcile_tool_batch,
                before_tool_call,
                before_model_request,
                input_policy,
                resolve_draft,
            )
        ):
            raise ValueError("session runtime handlers must be callable")
        self._declarations.session_runtime = SessionRuntimeDeclaration(
            before_request,
            run_finished,
            quiesce,
            acknowledge_delivery,
            reconcile_tool_batch,
            before_tool_call,
            before_model_request,
            input_policy,
            resolve_draft,
        )

    def register_tool_family(self, family_id: str, label: str) -> None:
        """Declare a presentation family that this Extension's Tools may join.

        The id is local to this Extension. The apply phase namespaces it by the
        Extension identity so unrelated Extensions cannot merge families by
        accidentally choosing the same id.
        """
        self._declarations.tool_families.append(ToolFamilyDeclaration(id=family_id, label=label))

    def register_command(
        self,
        name: str,
        description: str,
        handler: CommandHandler,
        *,
        argument: str = "optional",
        catalog_result: str = "notice",
        execution_mode: str = "serialized",
        argument_execution_mode: str | None = None,
        unavailable_surfaces: frozenset[str] | set[str] | tuple[str, ...] = (),
        argument_hint: str = "",
    ) -> None:
        """Declare a slash command for later application by Chat.

        ``argument_hint`` tells how to use the command in plain words (``your
        goal, or pause, resume, clear``); the WebUI shows it greyed after the
        typed command.

        Declaration is intentionally inert here. ``CommandDispatcher`` validates
        the metadata and installs the handler after Runtime has created its
        canonical dispatcher. A malformed or colliding command is diagnosed as
        one skipped capability without failing the rest of the Extension.
        """
        self._declarations.commands.append(
            CommandDeclaration(
                name=name,
                description=description,
                handler=handler,
                argument=argument,
                catalog_result=catalog_result,
                execution_mode=execution_mode,
                argument_execution_mode=argument_execution_mode,
                unavailable_surfaces=unavailable_surfaces,
                argument_hint=argument_hint,
            )
        )

    def register_recall_backend(self, name: str, factory: Callable[..., Any]) -> None:
        """Declare a session-recall backend (``RecallBackendContext -> RecallBackend``).

        Only collects the declaration; the runtime applies it onto the recall
        registry before the persisted ``recall.backend`` is resolved. A
        duplicate or non lowercase-snake_case name is skipped and diagnosed on
        this extension's record.
        """
        self._declarations.recall_backends.append(
            RecallBackendDeclaration(name=name, factory=factory)
        )

    def register_provider(self, definition: Mapping[str, Any], adapter_type: Any = None) -> None:
        """Declare a Provider with the normal Provider configuration shape.

        ``adapter_type`` optionally supplies a ``ProviderAdapter`` subclass;
        otherwise ``definition.adapter`` selects a bundled Adapter.
        """
        if not isinstance(definition, Mapping):
            raise ValueError("Provider definition must be an object")
        self._declarations.providers.append(
            ProviderDeclaration(deepcopy(dict(definition)), adapter_type)
        )

    def register_channel_platform(
        self,
        platform_id: str,
        label: str,
        factory: Callable[..., Any],
        *,
        settings_schema: dict[str, Any] | None = None,
    ) -> None:
        """Declare a Channel platform factory receiving config and ChannelAdapterContext."""
        self._declarations.channel_platforms.append(
            ChannelPlatformDeclaration(platform_id, label, factory, deepcopy(settings_schema))
        )

    def register_secret_source(self, source: Any) -> None:
        """Declare a Secret Source (a ``core.secrets.sources.SecretSource``), API 17.

        A source supplies the values of Agent Secrets bound to its entries, such
        as a password manager. Construct it without I/O; vBot calls its methods
        from worker threads. A ``name`` another loaded Extension already uses is
        skipped and diagnosed on this Extension's record.
        """
        from core.secrets.sources import secret_source_call

        with secret_source_call():
            name = getattr(source, "name", None)
        if not isinstance(name, str) or not _SOURCE_NAME.fullmatch(name):
            raise ValueError("secret source name must be lowercase letters, digits or hyphens")
        for attribute in ("label", "unlock_fields", "capabilities"):
            with secret_source_call():
                present = hasattr(source, attribute)
            if not present:
                raise ValueError(f"secret source {name!r} has no {attribute}")
        for method in ("status", "containers", "entries", "resolve", "unlock", "lock", "store"):
            with secret_source_call():
                present = callable(getattr(source, method, None))
            if not present:
                raise ValueError(f"secret source {name!r} has no {method}()")
        if name in self._declarations.secret_sources:
            raise ValueError(f"secret source already declared: {name}")
        self._declarations.secret_sources[name] = source

    def register_interaction_handler(self, prefix: str, handler: Callable[..., Any]) -> None:
        """Declare a channel-interaction (button-tap) handler for *prefix*.

        Only collects the declaration; the runtime builds the prefix map after
        every extension has registered. The handler is called
        ``handler(event, responder)`` for each tap whose callback ``data`` begins
        with ``"<prefix>:"`` (see :mod:`core.extensions.interactions`). A prefix
        already claimed by an earlier-loaded extension is skipped and diagnosed
        on this extension's record — extensions never override an existing
        prefix.
        """
        self._declarations.interaction_handlers.append(
            InteractionHandlerDeclaration(prefix=prefix, handler=handler)
        )

    def register_prompt_block(
        self,
        slug: str,
        *,
        default_text: str | None = None,
        render: Callable[..., str] | None = None,
        requires_tool: str | None = None,
    ) -> None:
        """Declare a System Prompt block (D6), static **or** dynamic.

        Only collects the declaration; the runtime rebuilds the block-definition
        list on every extension (re)load and hands it to the prompt manager (no
        live registry, no per-run reload). The block id is ``extension:<slug>`` and
        its owner is ``extension:<extension-name>`` — so gate 2 renders the block
        only while this extension is loaded, and an extension may declare several
        blocks by using distinct slugs (e.g. a static one and a dynamic one).

        ``requires_tool`` instead makes the owner ``tool:<requires_tool>``: the
        block renders only while the Agent's Tool list for the request contains
        that Tool, or with a trailing ``*`` any Tool whose name starts with the
        text before it (``"mcp_*"``). A block that explains a family of Tools thus
        appears exactly when the Model sees one of them; the Tools stop being
        listed when this extension unloads, so the block goes with them.

        Pass **exactly one** of ``default_text`` (a static, editable block whose
        text flows through the override cascade) or ``render`` (a dynamic,
        non-editable block whose text is produced at build time; a raising render
        drops only that block). Passing both or neither raises ``ValueError`` at
        declaration so the mistake surfaces in ``register()``, not deep in assembly.
        A slug colliding with another contributor's block id is resolved first-wins
        with a diagnostic when the definitions are built (mirroring tool collisions).
        """
        has_text = default_text is not None
        has_render = render is not None
        if has_text == has_render:
            raise ValueError("register_prompt_block requires exactly one of default_text / render")
        if requires_tool is not None and (
            not isinstance(requires_tool, str)
            or _REQUIRED_TOOL_PATTERN.fullmatch(requires_tool) is None
        ):
            raise ValueError(
                "register_prompt_block requires_tool must be a Tool name, "
                "optionally ending in * to match a name prefix"
            )
        self._declarations.prompt_blocks.append(
            PromptBlockDeclaration(
                slug=slug,
                default_text=default_text,
                render=render,
                requires_tool=requires_tool,
            )
        )

    def on_startup(self, handler: LifecycleHandler) -> None:
        """Declare a startup handler (sync or async, no args) fired post-bootstrap."""
        self._declarations.startup.append(handler)

    def on_shutdown(self, handler: LifecycleHandler) -> None:
        """Declare a shutdown handler (sync or async, no args) fired on runtime stop."""
        self._declarations.shutdown.append(handler)
