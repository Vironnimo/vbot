"""Provider-neutral inputs and validated results for structured decisions."""

from __future__ import annotations

import json
import math
from typing import Any, cast

from core.usage import normalize_request_usage, request_token_count
from core.utils.errors import TaskError

# The most characters a choice label (a key of choice criteria) has.
CHOICE_LABEL_LIMIT = 128
# The most options a choice and the most levels a score has (Decisions wire limits).
CHOICE_OPTION_LIMIT = 255
SCORE_LEVEL_LIMIT = 10

# The inclusive 0.02 boundary needs room for floating-point subtraction
# on the 0..9 level scale (for example, 1.02 - 1.0 is just over 0.02).
_DISTRIBUTION_TOLERANCE = 0.02 + 1e-12


class DecisionError(TaskError):
    """An expected decision operation failure with a stable public code."""

    def __init__(self, message: str, *, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.code = code


def json_copy(value: Any) -> Any:
    """Detach finite JSON data, rejecting oversized requests before transport."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        input_size = len(encoded.encode("utf-8"))
    except (ValueError, TypeError, RecursionError) as exc:
        raise DecisionError("Supply finite JSON values.") from exc
    if input_size > 1_000_000:
        raise DecisionError("The decision input exceeds the 1 MB limit.", code="too_large")
    return json.loads(encoded)


def text(value: Any, label: str, *, maximum: int = 100_000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise DecisionError(f"{label} must be non-empty text, at most {maximum} characters.")
    return value


def validate_questions(questions: Any) -> list[dict[str, Any]]:
    """Validate complete independent questions in the Decisions wire vocabulary."""
    if not isinstance(questions, list) or not questions:
        raise DecisionError("questions must contain at least one question.")
    questions = json_copy(questions)
    ids: set[str] = set()
    for question in questions:
        if not isinstance(question, dict) or set(question) - {
            "id",
            "type",
            "instructions",
            "criteria",
        }:
            raise DecisionError("Each question accepts id, type, instructions, and criteria only.")
        identifier = text(question.get("id"), "Question id", maximum=128)
        if identifier in ids:
            raise DecisionError(f"Question id {identifier!r} is duplicated.")
        ids.add(identifier)
        text(question.get("instructions"), f"Question {identifier} instructions")
        kind = question.get("type")
        criteria = question.get("criteria")
        if kind == "choice":
            if not isinstance(criteria, dict) or not 2 <= len(criteria) <= CHOICE_OPTION_LIMIT:
                raise DecisionError(
                    f"Question {identifier}: choice needs 2 to {CHOICE_OPTION_LIMIT} named "
                    "criteria."
                )
            for key, description in criteria.items():
                text(key, f"Question {identifier}: a choice label", maximum=CHOICE_LABEL_LIMIT)
                text(description, f"Question {identifier}: a choice description")
        elif kind == "score":
            if not isinstance(criteria, list) or not 2 <= len(criteria) <= SCORE_LEVEL_LIMIT:
                raise DecisionError(
                    f"Question {identifier}: score needs 2 to {SCORE_LEVEL_LIMIT} ordered "
                    "criteria, lowest first."
                )
            for level in criteria:
                text(level, "Score level")
        elif kind == "noul":
            if "criteria" in question:
                if not isinstance(criteria, dict) or set(criteria) != {"true", "false"}:
                    raise DecisionError(
                        f"Question {identifier}: noul criteria need true and false descriptions."
                    )
                for description in criteria.values():
                    text(description, "Noul criterion")
        else:
            raise DecisionError(f"Question {identifier}: type must be choice, score, or noul.")
    return cast(list[dict[str, Any]], questions)


def wire_questions(questions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Validated questions as the Decisions wire keys them: by id."""
    return {q["id"]: {k: v for k, v in q.items() if k != "id"} for q in questions}


def finite_number(value: Any, *, minimum: float = 0, maximum: float = math.inf) -> bool:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return minimum <= value <= maximum and math.isfinite(value)
    except OverflowError:
        return False


def validate_answers(payload: Any, questions: list[dict[str, Any]]) -> dict[str, Any]:
    """Reject mismatched, incomplete, or out-of-range Provider decisions."""

    def invalid() -> DecisionError:
        return DecisionError(
            "The Provider returned an invalid or incomplete decision result.", code="invalid_result"
        )

    if not isinstance(payload, dict):
        raise invalid()
    answers = payload.get("answers")
    if not isinstance(answers, dict) or set(answers) != {q["id"] for q in questions}:
        raise invalid()
    result: dict[str, Any] = {}
    for question in questions:
        identifier, kind = question["id"], question["type"]
        answer = answers[identifier]
        if not isinstance(answer, dict):
            raise invalid()
        if answer.get("type") == "refusal":
            result[identifier] = {"type": "refusal"}
            continue
        if answer.get("type") != kind:
            raise invalid()
        normalized: dict[str, Any] = {"type": kind}
        if kind == "noul":
            if not finite_number(answer.get("noul"), maximum=1):
                raise invalid()
            normalized["noul"] = answer["noul"]
        else:
            criteria = question["criteria"]
            labels = set(criteria) if kind == "choice" else {str(i) for i in range(len(criteria))}
            if kind == "choice":
                if not isinstance(answer.get("choice"), str) or answer["choice"] not in labels:
                    raise invalid()
                normalized["choice"] = answer["choice"]
            else:
                if not finite_number(answer.get("score"), maximum=len(criteria) - 1):
                    raise invalid()
                normalized["score"] = answer["score"]
            if "confidence" in answer:
                if not finite_number(answer["confidence"], maximum=1):
                    raise invalid()
                normalized["confidence"] = answer["confidence"]
            if "probabilities" in answer:
                probabilities = answer["probabilities"]
                if (
                    not isinstance(probabilities, dict)
                    or set(probabilities) != labels
                    or not all(finite_number(p, maximum=1) for p in probabilities.values())
                    or not math.isclose(
                        math.fsum(probabilities.values()), 1, abs_tol=_DISTRIBUTION_TOLERANCE
                    )
                ):
                    raise invalid()
                if kind == "score":
                    # Rounded probabilities may not sum to exactly one. Compare
                    # on the level scale without changing either reported value.
                    mean = math.fsum(
                        int(level) * p for level, p in probabilities.items()
                    ) / math.fsum(probabilities.values())
                    if not math.isclose(mean, answer["score"], abs_tol=_DISTRIBUTION_TOLERANCE):
                        raise invalid()
                normalized["probabilities"] = dict(probabilities)
        result[identifier] = normalized
    usage = payload.get("usage")
    if usage is None:
        usage = {}
    if not isinstance(usage, dict):
        raise invalid()
    normalized_usage = {
        key: usage[key] for key in ("input_tokens", "output_tokens") if usage.get(key) is not None
    }
    for details_key, wire_key, canonical_key in (
        ("input_tokens_details", "cached_tokens", "cache_read_tokens"),
        ("input_tokens_details", "cache_write_tokens", "cache_write_tokens"),
        ("output_tokens_details", "reasoning_tokens", "reasoning_tokens"),
    ):
        details = usage.get(details_key)
        if isinstance(details, dict) and details.get(wire_key) is not None:
            normalized_usage[canonical_key] = details[wire_key]
    normalized_usage = normalize_request_usage(normalized_usage)
    if any(request_token_count(value) is None for value in normalized_usage.values()):
        raise invalid()
    if usage.get("cost") is not None:
        if not finite_number(usage["cost"]):
            raise invalid()
        normalized_usage["cost"] = usage["cost"]
    if not isinstance(payload.get("model"), str) or not payload["model"]:
        raise invalid()
    return {"answers": result, "model": payload["model"], "usage": normalized_usage}
