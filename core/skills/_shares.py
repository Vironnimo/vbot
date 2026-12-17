"""Identity proofs for Skill Policy shares. Stored ids are addresses, never grants."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from core.config_validation import JsonDiagnostic, add_error
from core.skills.skill_validator import SKILL_NAME_TRIGGER_PATTERN
from core.utils.timestamps import parse_timestamp

if TYPE_CHECKING:
    from core.agents import AgentStore


type Shares = Mapping[str, Mapping[str, frozenset[str]]]


class ShareBinding(NamedTuple):
    owner: str
    name: str
    receiver: str
    owner_stamp: str
    receiver_stamp: str

    def retarget(self, old: str, new: str) -> ShareBinding:
        return self._replace(
            owner=new if self.owner == old else self.owner,
            receiver=new if self.receiver == old else self.receiver,
        )


def validate_bindings(diagnostics: list[JsonDiagnostic], rows: Any) -> None:
    from core.settings import is_valid_agent_id

    if not isinstance(rows, list):
        add_error(diagnostics, "$.share_bindings", "must be a list of Skill share bindings")
        return
    for index, row in enumerate(rows):
        try:
            if not isinstance(row, list) or not all(isinstance(item, str) for item in row):
                raise ValueError
            grant = ShareBinding(*row)
            if not is_valid_agent_id(grant.owner) or not is_valid_agent_id(grant.receiver):
                raise ValueError
            if not SKILL_NAME_TRIGGER_PATTERN.fullmatch(grant.name):
                raise ValueError
            parse_timestamp(grant.owner_stamp)
            parse_timestamp(grant.receiver_stamp)
            if grant.owner_stamp == grant.receiver_stamp:
                raise ValueError
        except TypeError, ValueError:
            add_error(
                diagnostics,
                f"$.share_bindings[{index}]",
                "expected owner, Skill, receiver and two distinct creation timestamps",
            )


def bound_shares(bindings: Iterable[ShareBinding]) -> Shares:
    result: dict[str, dict[str, frozenset[str]]] = {}
    for grant in bindings:
        skills = result.setdefault(grant.owner, {})
        skills[grant.name] = skills.get(grant.name, frozenset()) | {grant.receiver}
    return result


def live_bindings(agents: AgentStore, bindings: frozenset[ShareBinding]) -> frozenset[ShareBinding]:
    if not bindings:
        return bindings
    resolved = agents.resolve_incarnations(
        stamp for grant in bindings for stamp in (grant.owner_stamp, grant.receiver_stamp)
    )
    return frozenset(
        grant._replace(owner=resolved[grant.owner_stamp], receiver=resolved[grant.receiver_stamp])
        for grant in bindings
        if grant.owner_stamp in resolved and grant.receiver_stamp in resolved
    )
