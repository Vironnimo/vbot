"""A Connection and Account route for Adapter wire profiles and observations."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from core.providers.wire_observations import (
    WireObservations,
)
from core.providers.wire_profile import (
    WireProfile,
)

if TYPE_CHECKING:
    from core.providers.wire_profiles import WireProfiles


@dataclass(frozen=True)
class WireBinding:
    """One Adapter's view of wire profiles and learned facts for its Connection."""

    provider_id: str
    connection_id: str
    profiles: WireProfiles
    observations: WireObservations | None = None

    def for_route(self, endpoint: str, account_id: str) -> WireBinding:
        return _RoutedBinding(
            self.provider_id,
            self.connection_id,
            self.profiles,
            self.observations,
            endpoint,
            account_id,
        )

    def _route_scope(self) -> tuple[str, str]:
        return "", ""

    def _route_key(
        self, model_id: str, name: str, protocol: str | None, setting: int | None
    ) -> tuple[str, str, str, str, str, str]:
        protocol = protocol or self.profile(model_id).protocol
        endpoint, account = self._route_scope()
        route = f"{endpoint}|{protocol}"
        if setting is not None:
            route += f"|{setting}"
        return (
            self.provider_id,
            self.connection_id,
            route,
            account,
            model_id.split("::", 1)[0],
            name,
        )

    def route_fact(
        self, model_id: str, name: str, *, protocol: str | None = None, setting: int | None = None
    ) -> int | None:
        if self.observations is None:
            return None
        return self.observations.route_fact(self._route_key(model_id, name, protocol, setting))

    def remember_route(
        self, model_id: str, name: str, value: int = 1, *, setting: int | None = None
    ) -> None:
        if self.observations is not None:
            self.observations.remember_route(self._route_key(model_id, name, None, setting), value)

    def profile(self, model_id: str) -> WireProfile:
        return self.profiles.resolve(self.provider_id, self.connection_id, model_id)

    def observe_reasoning_field(self, model_id: str, field: str) -> None:
        if self.observations is not None:
            self.observations.record_reasoning_field(
                self.provider_id, self.connection_id, model_id, field
            )

    def observe_reasoning_returned(self, model_id: str) -> None:
        if self.observations is not None:
            self.observations.record_reasoning_returned(
                self.provider_id, self.connection_id, model_id
            )

    def observe_rejected_parameter(self, model_id: str, parameter: str) -> None:
        if self.observations is not None:
            self.observations.record_rejected_parameter(
                self.provider_id, self.connection_id, model_id, parameter
            )

    def observe_exclusive_parameters(self, model_id: str, group: Sequence[str]) -> None:
        if self.observations is not None:
            self.observations.record_exclusive_parameters(
                self.provider_id, self.connection_id, model_id, group
            )

    def observe_rejected_effort(self, model_id: str, effort: str) -> None:
        if self.observations is not None:
            self.observations.record_rejected_effort(
                self.provider_id, self.connection_id, model_id, effort
            )

    def observe_off_ignored(self, model_id: str) -> None:
        if self.observations is not None:
            self.observations.record_off_ignored(self.provider_id, self.connection_id, model_id)

    def observe_effort_updates_rejected(self, model_id: str) -> None:
        if self.observations is not None:
            self.observations.record_effort_updates_rejected(
                self.provider_id, self.connection_id, model_id
            )

    def observe_max_output_tokens(self, model_id: str, limit: int) -> None:
        if self.observations is not None:
            self.observations.record_max_output_tokens(
                self.provider_id, self.connection_id, model_id, limit
            )

    def observe_context_window(self, model_id: str, window: int) -> None:
        if self.observations is not None:
            self.observations.record_context_window(
                self.provider_id, self.connection_id, model_id, window
            )

    def observe_request_max_images(self, model_id: str, limit: int) -> None:
        if self.observations is not None:
            self.observations.record_request_max_images(
                self.provider_id, self.connection_id, model_id, limit
            )

    def learned_context_window(self, model_id: str) -> int | None:
        """The Context window a rejection stated for ``model_id`` on this Connection."""

        if self.observations is None:
            return None
        return self.observations.facts_for(
            self.provider_id, self.connection_id, model_id
        ).context_window


@dataclass(frozen=True)
class _RoutedBinding(WireBinding):
    endpoint: str = ""
    account_id: str = ""

    @override
    def _route_scope(self) -> tuple[str, str]:
        return self.endpoint, self.account_id
