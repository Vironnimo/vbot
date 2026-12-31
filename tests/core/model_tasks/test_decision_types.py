import copy

import pytest

from core.model_tasks.decision_types import (
    DecisionError,
    validate_answers,
    validate_questions,
)

QUESTIONS = [
    {
        "id": "category",
        "type": "choice",
        "instructions": "Classify the message",
        "criteria": {"bug": "Broken behavior", "other": "Other"},
    },
    {
        "id": "severity",
        "type": "score",
        "instructions": "Rate severity",
        "criteria": ["Minor", "Major"],
    },
    {"id": "clear", "type": "noul", "instructions": "Is the message clear?"},
]
RESULT = {
    "model": "typesafe/jev-version",
    "usage": {"input_tokens": 12, "output_tokens": 3},
    "answers": {
        "category": {
            "type": "choice",
            "choice": "bug",
            "probabilities": {"bug": 0.8, "other": 0.2},
            "confidence": 0.6,
        },
        "severity": {"type": "score", "score": 0.7},
        "clear": {"type": "noul", "noul": 0.9},
    },
}


def test_round_trip_preserves_questions_and_optional_absence():
    questions = validate_questions(QUESTIONS)
    assert questions == QUESTIONS and questions is not QUESTIONS
    assert validate_answers(RESULT, questions) == RESULT
    assert "confidence" not in validate_answers(RESULT, questions)["answers"]["severity"]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda q: q.append(copy.deepcopy(q[0])),
        lambda q: q[0].update(criteria={"one": "Only one"}),
        lambda q: q[1].update(criteria=[]),
        lambda q: q[1].update(criteria=["Only"]),
        lambda q: q[1].update(criteria=[str(n) for n in range(11)]),
        lambda q: q[0].update(criteria={str(n): "Option" for n in range(256)}),
        lambda q: q[2].update(criteria={"yes": "Yes", "no": "No"}),
        lambda q: q[0].update(instructions=""),
        lambda q: q[0].update(unknown="Do something else"),
    ],
)
def test_rejects_invalid_complete_questions(mutation):
    questions = copy.deepcopy(QUESTIONS)
    mutation(questions)
    with pytest.raises(DecisionError):
        validate_questions(questions)


@pytest.mark.parametrize(
    "answer",
    [
        {"type": "choice", "choice": "missing"},
        {"type": "choice", "choice": "bug", "confidence": True},
        {"type": "choice", "choice": "bug", "confidence": 10**400},
        {"type": "choice", "choice": "bug", "probabilities": {"bug": 0.8}},
        {"type": "choice", "choice": "bug", "probabilities": {"bug": 0.8, "other": 0.8}},
    ],
)
def test_rejects_incomplete_or_unusable_provider_answers(answer):
    payload = copy.deepcopy(RESULT)
    payload["answers"]["category"] = answer
    with pytest.raises(DecisionError) as error:
        validate_answers(payload, QUESTIONS)
    assert error.value.code == "invalid_result"


@pytest.mark.parametrize(
    ("score", "weights", "valid"),
    [
        (2, [1, 0, 0], False),
        (0, [0, 0, 1], False),
        (1, [0.5, 0, 0.5], True),
        (0.67, [0.333, 0.667, 0], True),
        (0.98, [0, 1, 0], True),
        (1.02, [0, 1, 0], True),
        (1.02001, [0, 1, 0], False),
        (1, [0.51, 0, 0.51], True),
        (1, [0.51001, 0, 0.51001], False),
    ],
)
def test_score_must_agree_with_its_distribution(score, weights, valid):
    question = {**QUESTIONS[1], "criteria": ["Low", "Medium", "High"]}
    answer = {
        "type": "score",
        "score": score,
        "probabilities": {str(i): p for i, p in enumerate(weights)},
    }
    payload = {"model": "fixture", "answers": {"severity": answer}}
    if valid:
        assert validate_answers(payload, [question])["answers"] == payload["answers"]
    else:
        with pytest.raises(DecisionError) as error:
            validate_answers(payload, [question])
        assert error.value.code == "invalid_result"


def test_rejects_provider_cost_outside_the_numeric_range():
    payload = copy.deepcopy(RESULT)
    payload["usage"]["cost"] = 10**400
    with pytest.raises(DecisionError) as error:
        validate_answers(payload, QUESTIONS)
    assert error.value.code == "invalid_result"


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, {}),
        (
            {
                "input_tokens": 12,
                "output_tokens": None,
                "input_tokens_details": {"cached_tokens": None},
                "cost": None,
            },
            {"input_tokens": 12},
        ),
        ({"cost": 0}, {"cost": 0}),
        (
            {
                "input_tokens": 10**400,
                "output_tokens": 3,
                "output_tokens_details": {"reasoning_tokens": 1_000_000_001},
                "cost": 0.01,
            },
            {"output_tokens": 3, "cost": 0.01},
        ),
    ],
)
def test_missing_or_oversized_usage_does_not_invalidate_decision_answers(usage, expected):
    payload = copy.deepcopy(RESULT)
    payload["usage"] = usage
    result = validate_answers(payload, QUESTIONS)
    assert result["answers"] == RESULT["answers"]
    assert result["usage"] == expected
