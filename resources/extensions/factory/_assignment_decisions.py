"""Publish immutable results, open versioned questions and consume operator replies."""

from __future__ import annotations

import json
import re
import sqlite3

from core.utils.timestamps import utc_now_timestamp

from ._assignments import active, allocate, assignment, decisions, fingerprint, progress
from ._native_records import Json, _dump, _error, _get, _text
from ._returns import enqueue

_RESULT_FIELDS = (
    "outcome",
    "recommendation",
    "tradeoffs",
    "assumptions",
    "dissent",
    "evidence",
    "gaps",
    "changes",
    "feedback",
    "choice",
    "rationale",
)
_DECISION_FIELDS = ("assumption", "affected_work", "continuing", "recommendation")
HANDOFF_FIELDS = (
    "repository",
    "source_ref",
    "source_sha",
    "target_ref",
    "target_sha",
)
OPTION_FIELDS = ("title", "description", "tradeoffs", "evidence", "preview", *HANDOFF_FIELDS)


def _sha(value: str) -> str:
    if not re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", value):
        raise _error("invalid_revision", "Supply a full commit SHA for each ref.")
    return value.lower()


def _options(args: Json, revision: int) -> list[Json]:
    raw = args.get("options", [])
    if not isinstance(raw, list) or len(raw) > 12:
        raise _error("invalid_options", "Supply up to 12 options with distinct titles.")
    options: list[Json] = []
    for index, value in enumerate(raw, 1):
        if isinstance(value, str):
            value = {"title": value}
        if not isinstance(value, dict) or set(value).difference(OPTION_FIELDS):
            raise _error(
                "invalid_options",
                f"Use these fields for option {index}: {', '.join(OPTION_FIELDS)}.",
            )
        option = {
            field: _text(
                value.get(field, ""),
                field,
                200 if field == "title" else 4000,
                required=field == "title",
            )
            for field in OPTION_FIELDS
            if field not in HANDOFF_FIELDS or value.get(field)
        }
        if any(field in option for field in HANDOFF_FIELDS):
            if not all(option.get(field) for field in HANDOFF_FIELDS):
                raise _error(
                    "missing_handoff_fields",
                    "For a manual handoff supply repository, both refs and full commit SHAs.",
                )
            if option["target_ref"] == option["source_ref"]:
                raise _error("invalid_revision", "Choose different source and target refs.")
            for key in ("source_sha", "target_sha"):
                option[key] = _sha(option[key])
        if any(other["title"] == option["title"] for other in options):
            raise _error("duplicate_option", "Give each option a different title.")
        options.append({"id": str(index), "revision": revision, **option})
    return options


def _open_decision(db: sqlite3.Connection, current: Json, args: Json, options: list[Json]) -> Json:
    required = args.get("required", False)
    question = _text(args.get("question", ""), "question", 2000, required=True)
    data = {field: _text(args.get(field, ""), field, 2000) for field in _DECISION_FIELDS}
    if not options:
        raise _error(
            "missing_options", "Give the user options with distinct titles for this question."
        )
    if all(option.get("repository") for option in options):
        raise _error(
            "manual_handoff",
            "A manual handoff has no executable action. Publish it without a question "
            "or include a selectable alternative.",
        )
    if required and not data["affected_work"]:
        raise _error("missing_impact", "Name the blocked work in affected_work, or omit required.")
    if not required and (not data["assumption"] or not data["continuing"]):
        raise _error(
            "missing_assumption",
            "For optional feedback, give your assumption and the work continuing without a reply.",
        )
    identifier = allocate(db, "fdc")
    db.execute(
        "INSERT INTO factory_decisions (id, factory_id, assignment_id, brief_revision, "
        "result_revision, required, question, body_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            identifier,
            current["factory_id"],
            current["id"],
            current["brief_revision"],
            current["result_revision"],
            int(required),
            question,
            _dump({**data, "options": options}),
            utc_now_timestamp(),
        ),
    )
    db.execute(
        "UPDATE factory_assignments SET revision=revision+1,updated_at=? WHERE id=?",
        (utc_now_timestamp(), current["id"]),
    )
    return {"decision_id": identifier, "required": required}


def _finish(db: sqlite3.Connection, current: Json) -> None:
    from ._board import waiting_on_round

    assignment_id = current["id"]
    if not db.execute(
        "SELECT 1 FROM factory_results WHERE assignment_id=? AND revision=? AND brief_revision=?",
        (assignment_id, current["result_revision"], current["brief_revision"]),
    ).fetchone():
        raise _error(
            "result_required", "Publish the outcome for the current brief before finishing."
        )
    if db.execute(
        "SELECT 1 FROM factory_decisions WHERE assignment_id=? AND required=1 AND state='open'",
        (assignment_id,),
    ).fetchone():
        raise _error(
            "decision_open", "Wait for the required choice before finishing this assignment."
        )
    if (
        waiting_on_round(db, assignment_id)
        or db.execute(
            "SELECT 1 FROM factory_returns WHERE assignment_id=? AND state IN ('pending','bound') "
            "UNION ALL SELECT 1 FROM factory_responses WHERE assignment_id=? "
            "AND addressed_by=0 "
            "UNION ALL SELECT 1 FROM factory_job_runs WHERE assignment_id=? "
            "AND state IN ('queued','running','needs_attention') "
            "UNION ALL SELECT 1 FROM native_executions e JOIN factory_participants p ON "
            "e.scope_id=p.id "
            "WHERE e.kind='participant' AND p.assignment_id=? AND p.id!=? "
            "AND e.state IN ('running','admitting','draining') LIMIT 1",
            (
                assignment_id,
                assignment_id,
                assignment_id,
                assignment_id,
                current["leader_participant_id"],
            ),
        ).fetchone()
    ):
        raise _error(
            "work_pending", "Work is pending. Publish without finish and yield for its return."
        )
    db.execute(
        "UPDATE factory_assignments SET state='done', waiting_reason='', revision=revision+1,"
        "updated_at=? WHERE id=?",
        (utc_now_timestamp(), assignment_id),
    )


def publish(
    db: sqlite3.Connection, assignment_id: str, action: str, args: Json, origin: Json
) -> Json:
    current = active(db, assignment_id)
    if not current["brief_revision"]:
        raise _error("missing_brief", "Read the original assignment before publishing an outcome.")
    revision = current["result_revision"]
    opening = action == "ask" or (action == "publish" and bool(args.get("question")))
    result: Json = {}
    if action == "publish":
        revision += 1
        data: Json = {
            key: _text(
                args.get(key, ""),
                key,
                2000 if key == "outcome" else 4000,
                required=key == "outcome",
            )
            for key in _RESULT_FIELDS
        }
        if not data["evidence"] and not data["gaps"]:
            raise _error(
                "missing_evidence",
                "Supply evidence of the outcome or describe gaps in verification.",
            )
        if data["choice"] and not data["rationale"]:
            raise _error("missing_rationale", "Explain your own choice in rationale.")
        if revision > 1 and not data["changes"]:
            raise _error(
                "missing_changes", "Describe what changed since the previous result in changes."
            )
        if (
            not (opening and args.get("required"))
            and not data["rationale"]
            and db.execute(
                "SELECT 1 FROM factory_decisions WHERE assignment_id=? AND state='open' "
                "AND required=1 AND result_revision>0",
                (assignment_id,),
            ).fetchone()
        ):
            raise _error(
                "decision_open",
                "Repeat the required question for this version or explain in rationale "
                "why its answer is no longer needed.",
            )
        options = _options(args, revision)
        data.update(options=options, origin=origin)
        responses = db.execute(
            "SELECT r.id FROM factory_responses r JOIN factory_returns e "
            "ON e.assignment_id=r.assignment_id AND e.source='response:'||r.id "
            "WHERE r.assignment_id=? AND r.addressed_by=0 AND e.state='delivered' ",
            (assignment_id,),
        ).fetchall()
        if responses and not data["feedback"]:
            raise _error(
                "missing_feedback",
                "Explain how the result addresses the user's feedback in feedback.",
            )
        if responses:
            data["response_ids"] = [row[0] for row in responses]
            db.executemany(
                "UPDATE factory_responses SET addressed_by=? WHERE id=?",
                [(revision, row[0]) for row in responses],
            )
        db.execute(
            "INSERT INTO factory_results "
            "(assignment_id,revision,brief_revision,body_json,created_at) "
            "VALUES (?,?,?,?,?)",
            (assignment_id, revision, current["brief_revision"], _dump(data), utc_now_timestamp()),
        )
        db.execute(
            "UPDATE factory_assignments SET result_revision=?, outcome=? WHERE id=?",
            (revision, data["outcome"], assignment_id),
        )
        db.execute(
            "UPDATE factory_decisions SET state='superseded' WHERE assignment_id=? "
            "AND state='open' AND result_revision>0",
            (assignment_id,),
        )
        progress(db, assignment_id)
        current = assignment(db, assignment_id)
    else:
        options = _options(args, revision or current["brief_revision"])
        if opening and revision:
            row = db.execute(
                "SELECT body_json FROM factory_results WHERE assignment_id=? AND revision=? "
                "AND brief_revision=?",
                (assignment_id, revision, current["brief_revision"]),
            ).fetchone()
            if row and not options:
                options = json.loads(row[0])["options"]
            elif row is None:
                current["result_revision"] = 0

    if opening:
        result = _open_decision(db, current, args, options)
    if action == "finish" or args.get("finish"):
        _finish(db, current)
    updated = assignment(db, assignment_id)
    return {
        "assignment_id": assignment_id,
        "state": updated["state"],
        "brief_revision": updated["brief_revision"],
        "result_revision": updated["result_revision"],
        **result,
    }


def respond(db: sqlite3.Connection, args: Json) -> Json:
    """Compare the exact presented choice and install the owed input in the same commit."""
    assignment_id = _text(args.get("assignment_id", ""), "assignment_id", 200, required=True)
    request_id = _text(args.get("request_id", ""), "request_id", 500, required=True)
    digest = fingerprint(args)
    prior = db.execute(
        "SELECT digest, receipt_json FROM factory_responses WHERE assignment_id=? AND request_id=?",
        (assignment_id, request_id),
    ).fetchone()
    if prior:
        if prior[0] != digest:
            raise _error("receipt_conflict", "This response id already recorded a different reply.")
        return dict(json.loads(prior[1]))

    current = assignment(db, assignment_id)
    if (
        current["state"] in {"draft", "stopped"}
        or _get(db, "factory", current["factory_id"])["state"] == "archived"
    ):
        raise _error("inactive_assignment", "Choose an assignment that can still receive feedback.")
    decision_id = args.get("decision_id") or ""
    decision = next(
        (item for item in decisions(db, assignment_id) if item["id"] == decision_id), None
    )
    revision = args["result_revision"]
    brief = args["brief_revision"]
    if decision_id:
        if not decision or (brief, revision) != (
            decision["brief_revision"],
            decision["result_revision"],
        ):
            raise _error(
                "stale_decision", "Reload the question and its exact version before answering."
            )
        if decision["state"] in {"answered", "retired"}:
            raise _error(
                "decision_closed", "That decision has already closed. Refresh the assignment."
            )
        options = decision["options"]
    else:
        viewed = db.execute(
            "SELECT body_json FROM factory_results WHERE assignment_id=? AND revision=? "
            "AND brief_revision=?",
            (assignment_id, revision, brief),
        ).fetchone()
        if not viewed:
            raise _error("stale_decision", "Reload the result you want to comment on.")
        options = json.loads(viewed[0])["options"]
    action = args["action"]
    feedback = args.get("feedback", "")
    _text(feedback, "feedback", 4000, required=action == "request_changes")
    option_id = args.get("option_id", "")
    choice = next((option for option in options if option["id"] == option_id), None)
    if option_id and not choice:
        raise _error("invalid_choice", "Choose an option from the displayed version.")
    if action == "choose":
        if not decision or not choice:
            raise _error("invalid_choice", "Choose an option from the displayed question.")
        if (
            decision["state"] != "open"
            or brief != current["brief_revision"]
            or (revision and revision != current["result_revision"])
        ):
            raise _error(
                "stale_decision",
                "This proposal changed. Review the current result before choosing.",
            )
        if choice.get("repository"):
            raise _error(
                "manual_handoff",
                "Inspect the recorded revisions or request changes. Integration is manual.",
            )
    elif action != "request_changes":
        raise _error("invalid_response", "Choose an option or request changes with feedback.")
    response_id = allocate(db, "frp")
    response: Json = {
        "id": response_id,
        "assignment_id": assignment_id,
        "decision_id": decision_id,
        "action": action,
        "option_id": option_id,
        "choice": choice["title"] if choice else "",
        "feedback": feedback,
        "brief_revision": brief,
        "result_revision": revision,
        "created_at": utc_now_timestamp(),
        "state": "queued",
        "addressed_by": 0,
    }
    if decision and decision["state"] == "open":
        db.execute(
            "UPDATE factory_decisions SET state='answered', response_json=? WHERE id=?",
            (_dump(response), decision_id),
        )
        decision.update(state="answered", response=response)
    if current["state"] in {"blocked", "done"}:
        db.execute(
            "UPDATE factory_assignments SET state='active',waiting_reason='' WHERE id=?",
            (assignment_id,),
        )
    progress(db, assignment_id)
    if not enqueue(
        db,
        factory_id=current["factory_id"],
        assignment_id=assignment_id,
        source=f"response:{response_id}",
        payload={
            "kind": "response",
            "question": decision["question"] if decision else "",
            "reply": response,
            "latest_result_revision": current["result_revision"],
        },
    ):
        raise _error(
            "unavailable_leader", "The Leader cannot receive this response. Refresh the assignment."
        )
    receipt = {
        "decision": decision,
        "response": response,
        "assignment": assignment(db, assignment_id),
    }
    db.execute(
        "INSERT INTO factory_responses "
        "(id,assignment_id,request_id,digest,body_json,receipt_json,created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            response_id,
            assignment_id,
            request_id,
            digest,
            _dump(response),
            _dump(receipt),
            response["created_at"],
        ),
    )
    return receipt
