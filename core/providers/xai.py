"""xAI Responses adapter for API-key and SuperGrok OAuth Connections.

Every xAI request speaks the stateless ``/responses`` protocol. Its request
shape (optional parameters, reasoning, media) comes from the wire profile
(``resources/wire/xai.json``) through the inherited Responses codec.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar, Literal, override

from core.models.pricing import nonnegative_amount
from core.providers._openai_policy import prompt_cache_key
from core.providers.openai import OpenAIAdapter
from core.providers.providers import ConnectionConfig
from core.providers.wire_profile import Protocol

# xAI reports billed cost in ticks: https://docs.x.ai/developers/cost-tracking
XAI_TICKS_PER_USD = 10_000_000_000


def xai_usage_extras(usage: Any) -> dict[str, Any]:
    """Map xAI's billed ``usage.cost_in_usd_ticks`` to canonical ``reported_cost_usd``.

    The amount is what xAI bills for the request: after cache discounts and
    including server-side Tool fees. An absent or invalid value adds nothing.
    """

    if not isinstance(usage, Mapping):
        return {}
    ticks = nonnegative_amount(usage.get("cost_in_usd_ticks"))
    if ticks is None:
        return {}
    return {"reported_cost_usd": ticks / XAI_TICKS_PER_USD}


class XAIAdapter(OpenAIAdapter):
    """Translate vBot requests to xAI's stateless ``/responses`` protocol."""

    WIRE_PROTOCOLS: ClassVar[tuple[Protocol, ...]] = ("responses",)

    _responses_usage_extras = staticmethod(xai_usage_extras)

    @classmethod
    @override
    def accepts_discovered_model(
        cls,
        raw: Mapping[str, Any],
        connection: ConnectionConfig | None,
    ) -> bool:
        """Keep every entry of xAI's Model listing."""

        del cls, raw, connection
        return True

    @override
    def request_context_kwargs(
        self,
        *,
        agent_id: str,
        session_id: str,
        project_id: str | None = None,
        prompt_cache_affinity_id: str | None = None,
        session_generation_id: str | None = None,
        request_kind: Literal["chat", "compaction", "utility"] = "chat",
    ) -> dict[str, Any]:
        """Route cache-compatible Session prefixes to the same xAI cache shard."""

        del project_id, session_generation_id, request_kind
        return {
            "prompt_cache_key": prompt_cache_key(agent_id, session_id, prompt_cache_affinity_id)
        }
