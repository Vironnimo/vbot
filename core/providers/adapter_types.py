"""The Adapter class each Provider ``adapter`` selector names.

Kept apart from :mod:`core.providers.runtime` so wire clients can resolve an
Adapter's class-level facts (such as its OpenAI-compatible base URL) without
importing the runtime's storage and Model DB machinery.
"""

from __future__ import annotations

from collections.abc import Iterator, MutableMapping
from importlib import import_module
from typing import TYPE_CHECKING, cast, override

if TYPE_CHECKING:
    from core.providers.adapter import ProviderAdapter
    from core.providers.providers import ProviderConfig


class _AdapterTypes(MutableMapping[str, type["ProviderAdapter"]]):
    """Config validation checks names. Only a selected Adapter loads its implementation."""

    def __init__(self) -> None:
        self._types: dict[str, str | type[ProviderAdapter]] = {
            "openai_compatible": "core.providers.openai_compatible.OpenAICompatibleAdapter",
            "openai": "core.providers.openai.OpenAIAdapter",
            "openrouter": "core.providers.openrouter.OpenRouterAdapter",
            "kimi": "core.providers.kimi.KimiAdapter",
            "minimax": "core.providers.minimax.MiniMaxAdapter",
            "mistral": "core.providers.mistral.MistralAdapter",
            "nous": "core.providers.nous.NousAdapter",
            "nvidia": "core.providers.nvidia.NvidiaAdapter",
            "stepfun": "core.providers.stepfun.StepFunAdapter",
            "opencode_go": "core.providers.opencode_go.OpenCodeGoAdapter",
            "opencode_zen": "core.providers.opencode_zen.OpenCodeZenAdapter",
            "github_copilot": "core.providers.github_copilot.GitHubCopilotAdapter",
            "google": "core.providers.google.GoogleAdapter",
            "anthropic": "core.providers.anthropic.AnthropicAdapter",
            "claude_agent": "core.providers.claude_agent.ClaudeAgentAdapter",
            "ollama": "core.providers.ollama.OllamaAdapter",
            "ollama_cloud": "core.providers.ollama.OllamaCloudAdapter",
            "lmstudio": "core.providers.lmstudio.LMStudioAdapter",
            "xai": "core.providers.xai.XAIAdapter",
        }

    @override
    def __contains__(self, name: object) -> bool:
        return name in self._types

    @override
    def __getitem__(self, name: str) -> type[ProviderAdapter]:
        value = self._types[name]
        if isinstance(value, str):
            module, attribute = value.rsplit(".", 1)
            value = cast("type[ProviderAdapter]", getattr(import_module(module), attribute))
            self._types[name] = value
        return value

    @override
    def __setitem__(self, name: str, value: type[ProviderAdapter]) -> None:
        self._types[name] = value

    @override
    def __delitem__(self, name: str) -> None:
        del self._types[name]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._types)

    @override
    def __len__(self) -> int:
        return len(self._types)


ADAPTER_TYPES = _AdapterTypes()


def adapter_type_for_config(config: ProviderConfig) -> type[ProviderAdapter] | None:
    """Resolve the exact live Adapter registration of a Provider configuration."""
    config.ensure_available()
    return config.extension_adapter or ADAPTER_TYPES.get(config.adapter)


def discovery_adapter_type(adapter: str | ProviderConfig) -> type[ProviderAdapter] | None:
    """Resolve catalog behavior from the shared Adapter registration."""

    adapter_class = (
        ADAPTER_TYPES.get(adapter) if isinstance(adapter, str) else adapter_type_for_config(adapter)
    )
    # Cloud chat uses OpenAI compatibility; discovery uses /api/tags and /api/show.
    from core.providers.ollama import OllamaAdapter, OllamaCloudAdapter

    return OllamaAdapter if adapter_class is OllamaCloudAdapter else adapter_class


def openai_compatible_base_url(adapter: str | ProviderConfig, base_url: str) -> str:
    """Return the OpenAI-compatible API base for a Provider's configured base URL.

    An unknown selector keeps the configured base, the convention of every
    OpenAI-compatible Provider.
    """

    adapter_class = (
        ADAPTER_TYPES.get(adapter) if isinstance(adapter, str) else adapter_type_for_config(adapter)
    )
    return adapter_class.openai_compatible_base_url(base_url) if adapter_class else base_url
