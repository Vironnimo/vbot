"""Required Skill and environment checks, with operation-local DFS state."""

from __future__ import annotations

import os
import shutil
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from io import StringIO
from typing import TYPE_CHECKING

from core.skills.requirements import (
    AVAILABLE,
    RequirementCheck,
    RequirementGroup,
    RequirementNode,
    SkillAvailability,
)

if TYPE_CHECKING:
    from pathlib import Path

    from core.skills.skills import SkillMetadata


@dataclass(frozen=True, slots=True)
class _UnavailableDependency:
    name: str
    reasons: tuple[_Reason, ...]


type _Reason = str | _UnavailableDependency
type _Node = SkillMetadata | RequirementNode


@dataclass(frozen=True, slots=True)
class _Evaluation:
    missing: tuple[_Reason, ...] = ()
    reusable: bool = True


_SATISFIED = _Evaluation()


class RequirementEvaluator:
    """Check one registry snapshot under one allowlist."""

    def __init__(
        self,
        skills: Mapping[str, SkillMetadata],
        allowed: set[str],
        environment_value: Callable[[str], str | None],
    ) -> None:
        self._skills = skills
        self._allowed = allowed
        self._environment_value = environment_value
        # Distinct names can resolve to one file. A check through either name
        # can hit the other name's path on a later walk even without a back edge
        # on this walk.
        self._aliased_paths = {
            path
            for path, count in Counter(skill.path for skill in skills.values()).items()
            if count > 1
        }
        self._required_results: dict[int, _Evaluation] = {}

    def is_available(self, skill: SkillMetadata) -> bool:
        return not self._evaluate(skill).missing

    def availability(self, skill: SkillMetadata) -> SkillAvailability:
        missing = tuple(_render(reason) for reason in self._evaluate(skill).missing)
        # Optional edges start a new walk, so they cannot make this Skill a
        # required ancestor of a Skill that happens to depend on it.
        optional_missing = tuple(
            _render(reason)
            for optional in skill.requirements.optional
            for reason in self._evaluate(optional).missing
        )
        if missing:
            return SkillAvailability("unavailable", missing, optional_missing)
        if optional_missing:
            return SkillAvailability("available", (), optional_missing)
        return AVAILABLE

    def _evaluate(self, root: _Node) -> _Evaluation:
        # Every scheduled node leaves one result. An expanded node consumes
        # its children's results first, in their original declaration order.
        pending: list[tuple[_Node, bool]] = [(root, False)]
        results: list[_Evaluation] = []
        active: dict[Path, str] = {}
        while pending:
            node, expanded = pending.pop()
            if expanded:
                if isinstance(node, RequirementGroup):
                    first = len(results) - len(node.children)
                    group = _evaluate_group(node, results[first:])
                    results[first:] = [group]
                elif isinstance(node, RequirementCheck):
                    result = results.pop()
                    if result.missing:
                        result = _Evaluation(
                            (_UnavailableDependency(node.name, result.missing),), result.reusable
                        )
                    results.append(result)
                else:
                    del active[node.path]
                    results[-1] = self._complete(node, results[-1])
                continue

            if isinstance(node, RequirementGroup):
                pending.append((node, True))
                pending.extend((child, False) for child in reversed(node.children))
            elif isinstance(node, RequirementCheck):
                if node.kind != "skill":
                    results.append(self._check_environment(node))
                elif (dependency := self._skills.get(node.name)) is None:
                    results.append(_Evaluation((f"missing skill '{node.name}'",)))
                elif node.name not in self._allowed:
                    results.append(
                        _Evaluation((f"skill '{node.name}' is not allowed for this agent",))
                    )
                else:
                    pending.extend(((node, True), (dependency, False)))
            elif node.path in active:
                cycle = " -> ".join((*active.values(), node.name))
                results.append(_Evaluation((f"skill dependency cycle: {cycle}",), reusable=False))
            elif (cached := self._required_results.get(id(node))) is not None:
                results.append(cached)
            elif node.requirements.required is None:
                results.append(self._complete(node, _SATISFIED))
            else:
                active[node.path] = node.name
                pending.extend(((node, True), (node.requirements.required, False)))
        return results.pop()

    def _complete(self, skill: SkillMetadata, result: _Evaluation) -> _Evaluation:
        if result.reusable:
            if skill.path in self._aliased_paths:
                return _Evaluation(result.missing, reusable=False)
            # Registry metadata objects remain live for the evaluator's lifetime.
            self._required_results[id(skill)] = result
        return result

    def _check_environment(self, check: RequirementCheck) -> _Evaluation:
        if check.kind == "binary":
            path = self._environment_value("PATH")
            if shutil.which(check.name, path=os.defpath if path is None else path) is None:
                return _Evaluation((f"missing binary '{check.name}'",))
        elif not self._environment_value(check.name):
            return _Evaluation((f"missing environment variable '{check.name}'",))
        return _SATISFIED


def _evaluate_group(group: RequirementGroup, children: Sequence[_Evaluation]) -> _Evaluation:
    reusable = all(child.reusable for child in children)
    if group.operator == "all":
        missing = tuple(reason for child in children for reason in child.missing)
    elif any(not child.missing for child in children):
        missing = ()
    else:
        alternatives = ", ".join(child.describe() for child in group.children)
        missing = (f"requires one of: {alternatives}",)
    return _Evaluation(missing, reusable)


def _render(reason: _Reason) -> str:
    """Expand shared dependency evidence only for a caller requesting diagnostics."""
    output = StringIO()
    pending = [reason]
    while pending:
        part = pending.pop()
        if isinstance(part, str):
            output.write(part)
        else:
            output.write(f"skill '{part.name}' is unavailable: ")
            for index, child in enumerate(reversed(part.reasons)):
                if index:
                    pending.append("; ")
                pending.append(child)
    return output.getvalue()
