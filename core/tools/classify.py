"""Agent access to the Decision Model: typed answers about each of several texts."""

from __future__ import annotations

import json
from functools import cache
from typing import Any

from core.model_tasks import TaskUsageContext
from core.model_tasks.decision_types import DecisionError
from core.model_tasks.decisions import ITEM_LIMIT, NOT_CONFIGURED_MESSAGE, DecisionService
from core.secrets._references import map_strings
from core.secrets.agent_secrets import SecretMasker
from core.tools._classify_arguments import normalize_classify_arguments, wire_question
from core.tools.contracts import ToolContract, compile_tool_contract
from core.tools.tools import ToolContext, ToolDisplay, ToolRegistry, tool_failure, tool_success

CLASSIFY_DESCRIPTION = (
    "Classify texts with a separate decision model to filter, sort or label many items, "
    "or estimate a probability of yes. It sees only what you pass and gives no reasons. "
    "Use code for exact counts, calculations and date comparisons."
)
CLASSIFY_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": ITEM_LIMIT,
            "description": (
                "Texts to classify, such as one file path with its first lines per item. Each "
                "item is judged on its own with every question."
            ),
        },
        "context": {
            "type": "string",
            "description": (
                "Text every item is judged against, such as the task or the user's request. "
                "Omit when the questions say everything needed."
            ),
        },
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": (
                            "Labels answers when asking several questions. Omit to use q1, q2, ..."
                        ),
                    },
                    "type": {
                        "type": "string",
                        "enum": ["yes_no", "choice", "score"],
                        "description": (
                            "yes_no: probability of yes, 0 to 1. choice: one label from "
                            "options. score: an expected level, starting at 0; it can fall "
                            "between levels. Use choice with an unknown option when the item "
                            "might not answer the question."
                        ),
                    },
                    "instructions": {
                        "type": "string",
                        "description": "The complete question about one item.",
                    },
                    "options": {
                        "type": "object",
                        "description": (
                            "Required for choice: each label mapped to what it means, e.g. "
                            '{"bug":"Broken functionality","other":"Anything else"}. When '
                            "both are possible, distinguish insufficient information from a "
                            "known case outside your categories."
                        ),
                    },
                    "levels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Required for score: what each level means, lowest first; 2 to 10."
                        ),
                    },
                },
                "required": ["type", "instructions"],
            },
        },
    },
    "required": ["items", "questions"],
}

_EXCERPT_LENGTH = 50


@cache
def _repair_contract() -> ToolContract:
    return compile_tool_contract(
        name="classify", input_schema=CLASSIFY_PARAMETERS, require_closed_input=False
    )


def _normalize_classify_arguments(arguments: Any) -> Any:
    return normalize_classify_arguments(_repair_contract(), arguments)


def register_classify_tool(registry: ToolRegistry, service: DecisionService) -> None:
    async def handler(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        items = arguments["items"]
        questions = arguments["questions"]
        try:
            outcomes = await service.classify(
                items,
                [wire_question(question) for question in questions],
                context=arguments.get("context"),
                secret_masker=lambda: registry.secret_masker_for(context),
                usage_context=TaskUsageContext(
                    agent_id=context.agent_id,
                    project_id=context.project_id,
                    session_id=context.session_id,
                    run_id=context.run_id,
                    owner_name=context.execution_owner.extension
                    if context.execution_owner
                    else None,
                    group_id=context.execution_owner.group_id if context.execution_owner else None,
                ),
            )
        except DecisionError as exc:
            return tool_failure(exc.code, str(exc))
        errors = [outcome for outcome in outcomes if isinstance(outcome, DecisionError)]
        if len(errors) == len(outcomes):
            return _failed_batch(errors)
        masker = registry.secret_masker_for(context)
        return tool_success({"content": _result_text(items, questions, outcomes, masker)})

    registry.register(
        "classify",
        CLASSIFY_DESCRIPTION,
        CLASSIFY_PARAMETERS,
        handler,
        summary="Label or filter many texts with a separate decision model.",
        family="execution",
        open_input_schema=True,
        argument_normalizer=_normalize_classify_arguments,
        ready=service.available,
        readiness_hint=NOT_CONFIGURED_MESSAGE,
        result_schema={"type": "object", "required": ["content"]},
        display=ToolDisplay(summary_builder=_summary),
    )


def _failed_batch(errors: list[DecisionError]) -> dict[str, Any]:
    by_cause: dict[tuple[str, str], list[int]] = {}
    for number, error in enumerate(errors, 1):
        by_cause.setdefault((error.code, str(error)), []).append(number)
    if len(by_cause) == 1:
        code, message = next(iter(by_cause))
        prefix = "No item was classified. " if len(errors) > 1 else ""
        return tool_failure(code, prefix + message)
    codes = {code for code, _ in by_cause}
    lines = ["No item was classified."]
    for (_, message), numbers in by_cause.items():
        label = "Item" if len(numbers) == 1 else "Items"
        lines.append(f"{label} {', '.join(map(str, numbers))}: {message}")
    return tool_failure(
        codes.pop() if len(codes) == 1 else "classification_failed", "\n".join(lines)
    )


def _summary(raw_arguments: dict[str, Any]) -> str:
    try:
        arguments = _normalize_classify_arguments(raw_arguments)
    except ValueError:
        arguments = raw_arguments
    if not isinstance(arguments, dict):
        return ""
    items = arguments.get("items")
    count = len(items) if isinstance(items, list) else 0
    return f"{count} item" if count == 1 else f"{count} items"


def _result_text(
    items: list[Any],
    questions: list[dict[str, Any]],
    outcomes: list[dict[str, Any] | DecisionError],
    masker: SecretMasker,
) -> str:
    """One line per item in item order; failed items are named for a repeated call."""
    several = len(items) > 1
    lines: list[str] = []
    failed: list[int] = []
    for number, (item, outcome) in enumerate(zip(items, outcomes, strict=True), 1):
        prefix = f"item {number} ({_excerpt(item, masker)}): " if several else ""
        if isinstance(outcome, DecisionError):
            failed.append(number)
            lines.append(f"{prefix}not classified: {outcome}")
            continue
        answers = [
            ("" if len(questions) == 1 else f"{question['id']}: ")
            + _answer_text(question, outcome["answers"][question["id"]], masker)
            for question in questions
        ]
        lines.append(prefix + "; ".join(answers))
    if failed:
        numbers = ", ".join(str(number) for number in failed)
        noun = "item" if len(failed) == 1 else "items"
        lines.append(f"\nFor another attempt, include only {noun} {numbers}.")
    return "\n".join(lines)


def _excerpt(item: Any, masker: SecretMasker) -> str:
    if isinstance(item, str):
        text = masker.guard_layout(item)
    else:
        projected = map_strings(
            item, lambda value: masker.mask(masker.guard_layout(value)), include_keys=True
        )
        text = json.dumps(projected, ensure_ascii=False)
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    line = " ".join(line.split())
    return _short_text(line, _EXCERPT_LENGTH, masker)


def _short_text(text: str, limit: int, masker: SecretMasker) -> str:
    if len(text) > limit:
        text = masker.guard_slice(text, 0, limit - 3) + "..."
    projected = masker.mask(text)
    if len(projected) > limit:
        return masker.guard_slice(projected, 0, limit - 3) + "..."
    return projected


def _answer_text(question: dict[str, Any], answer: dict[str, Any], masker: SecretMasker) -> str:
    if answer.get("type") == "refusal":
        return "not answered: the model declined this question"
    kind = question["type"]
    if kind == "yes_no":
        return f"probability of yes {_number(answer['noul'])}"
    if kind == "choice":
        options = question["options"]
        text = str(answer["choice"])
        # Options numbered from 1 carry their meaning only in the options; the
        # answer quotes the chosen one, so the number needs no lookup.
        if list(options) == [str(number) for number in range(1, len(options) + 1)]:
            shown = _short_text(masker.guard_layout(str(options[text])), 80, masker)
            text += f" {shown!r}"
    else:
        text = f"level {_number(answer['score'])} on levels 0-{len(question['levels']) - 1}"
    details = []
    if "confidence" in answer:
        details.append(f"confidence {_number(answer['confidence'])}")
    if "probabilities" in answer:
        details.append(
            ", ".join(
                f"{label} {_number(value)}" for label, value in answer["probabilities"].items()
            )
        )
    return f"{text} ({'; '.join(details)})" if details else text


def _number(value: Any) -> str:
    if isinstance(value, float):
        rounded = f"{value:.3g}"
        if float(rounded).is_integer() and not value.is_integer():
            return str(value)
        return rounded
    return str(value)
