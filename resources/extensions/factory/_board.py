"""Private assignment Board. Only verified participant Sessions can act here."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from core.tools import ToolContext, tool_failure, tool_success
from core.tools.arguments import optional_string, required_string
from core.tools.contracts import ToolContractError
from core.utils.ids import new_id
from core.utils.timestamps import canonical_timestamp, parse_canonical_timestamp, utc_now_timestamp
from core.utils.workers import settle_before_cancelling

from . import _assignments as assignments
from . import _board_read as views
from ._board_events import board_delivery_allowed as board_delivery_allowed
from ._board_events import expire_rounds as expire_rounds
from ._board_events import missing_proposal as missing_proposal
from ._board_events import next_cutoff as next_cutoff
from ._board_events import notify, ready
from ._board_events import waiting_on_round as waiting_on_round
from .store import FactoryError

if TYPE_CHECKING:
    from .extension import FactoryExtension

type Json = dict[str, Any]

_LEADER = ("commission", "open", "reveal", "invite", "revoke", "close")
_ACTIONS = ("list", "read", "submit", "decline", "post", "verify", *_LEADER)
_END_TURN = {"submit", "decline"}
_STRING = {"type": "string"}
_IDS = {"type": "array", "items": _STRING}

BOARD_OPERATION_DESCRIPTIONS = {
    "board.get": "Read an assignment's discussions and published contributions."
}
BOARD_OPERATION_SCHEMAS = {
    "board.get": {
        "type": "object",
        "properties": {"assignment_id": _STRING, "discussion_id": _STRING, "after": _STRING},
        "required": ["assignment_id"],
        "additionalProperties": False,
    }
}

BOARD_PRIVATE_TOOLS = {
    "factory_board": (
        "Compare proposals and discuss this assignment with its participants. "
        "Only the Leader can commission, open, reveal, invite, revoke or close.",
        {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": (
                        "Commission requests independent proposals and ends your turn "
                        "when a candidate is queued. "
                        "Open starts a direct discussion. Submit and decline end your turn. "
                        "Reveal publishes the selected revisions together. "
                        "Use verify with evidence before reporting a finding as fixed."
                    ),
                },
                "discussion_id": {
                    **_STRING,
                    "description": "Required except for list, commission and open.",
                },
                "purpose": {
                    **_STRING,
                    "description": "For commission and open, state what needs answering.",
                },
                "member_id": {**_STRING, "description": "For commission, choose one Specialist."},
                "candidates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "model": _STRING,
                            "thinking_effort": _STRING,
                            "instructions": _STRING,
                        },
                    },
                    "description": (
                        "For commission, one Session per candidate. "
                        "Omitted settings use the Specialist's defaults."
                    ),
                },
                "criteria": {
                    **_STRING,
                    "description": "For commission, how to compare the proposals.",
                },
                "cutoff": {
                    **_STRING,
                    "description": "For commission, ISO 8601 with offset. Omit for one hour.",
                },
                "participants": {
                    **_IDS,
                    "description": (
                        "Participant IDs to invite or revoke. "
                        "For open and reveal, specify the roster except the Leader."
                    ),
                },
                "history": {
                    "type": "string",
                    "enum": ["all", "new"],
                    "description": "For invite, share all history or just future posts.",
                },
                "entry_ids": {
                    **_IDS,
                    "description": "For reveal, revision IDs from read, one per author.",
                },
                "gaps": {
                    **_STRING,
                    "description": "For reveal, account for missing or omitted alternatives.",
                },
                "text": {
                    **_STRING,
                    "description": (
                        "Proposal for submit, reason for decline, "
                        "message for post or finding for verify."
                    ),
                },
                "evidence": {
                    **_STRING,
                    "description": (
                        "Shared facts for commission or open. "
                        "For verify, what you tested and the result."
                    ),
                },
                "reply_to": {
                    **_STRING,
                    "description": "For post or verify, quote an entry and notify its author.",
                },
                "mentions": {
                    **_IDS,
                    "description": "For post or verify, participant IDs to notify.",
                },
                "entry_id": {**_STRING, "description": "For read, select one entry."},
                "after": {
                    **_STRING,
                    "description": "For list or read, pass the previous next_after.",
                },
            },
        },
    )
}


def _text(args: Json, name: str, *, required: bool = False, limit: int = 12000) -> str:
    value = args.get(name)
    if required:
        value = required_string(value, field_name=name, strip=False)
    elif value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        raise FactoryError(
            "invalid_arguments", f"Use at most {limit} characters of text for {name}."
        )
    return value


def _selector(args: Json, name: str, *, required: bool = False) -> str:
    if required:
        return required_string(args.get(name), field_name=name)
    return optional_string(args.get(name), field_name=name) or ""


def _ids(args: Json, name: str, *, empty: bool = False) -> list[str]:
    values = args.get(name)
    if not isinstance(values, list) or (not values and not empty):
        raise FactoryError("invalid_arguments", f"Supply {name} as a list of IDs.")
    return list(dict.fromkeys(required_string(item, field_name=name) for item in values))


def _identifier(conn: sqlite3.Connection, prefix: str) -> str:
    table = "factory_discussions" if prefix == "fdi" else "factory_contributions"
    return new_id(
        prefix,
        claim=lambda key: not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (key,)).fetchone(),
    )


async def board_operation(service: FactoryExtension, arguments: Json) -> Json:
    """Registered operator-only. Earlier drafts stay private even in this view."""
    assignment_id = _selector(arguments, "assignment_id", required=True)
    identifier = _selector(arguments, "discussion_id")
    after = _selector(arguments, "after")

    def snapshot(conn: sqlite3.Connection) -> Json:
        assignments.assignment(conn, assignment_id)
        if identifier:
            item = views.discussion(conn, assignment_id, identifier)
            return {
                "discussions": [views.read(conn, item, participant_id="", after=after)],
                "next_after": "",
            }
        result = views.discussions(conn, assignment_id, "", after)
        result["discussions"] = [
            views.read(conn, views.discussion(conn, assignment_id, d["id"]), participant_id="")
            for d in result["discussions"]
        ]
        return result

    return await service.records().database.read_async(snapshot)


async def _candidates(service: FactoryExtension, assignment_id: str, args: Json) -> list[Json]:
    member_id = _selector(args, "member_id", required=True)
    candidates = args.get("candidates")
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= 12:
        raise FactoryError(
            "invalid_arguments",
            "Use 1 to 12 candidates with optional model, thinking_effort and instructions.",
        )
    options = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or candidate.keys() - {
            "model",
            "thinking_effort",
            "instructions",
        }:
            raise FactoryError(
                "invalid_arguments",
                "Use model, thinking_effort and instructions for each candidate.",
            )
        model = _selector(candidate, "model")
        effort = _selector(candidate, "thinking_effort")
        problem = ""
        try:
            await service.assignments.validate_model(assignment_id, member_id, model, effort)
        except FactoryError as error:
            if error.code not in {"model_unavailable", "reasoning_unavailable"}:
                raise
            problem = str(error)
        options.append(
            {
                "model": model,
                "thinking_effort": effort,
                "instructions": _text(candidate, "instructions"),
                "problem": problem,
            }
        )
    return options


def _grant(
    conn: sqlite3.Connection, item: Json, target: str, *, status: str, history_after: int = -1
) -> None:
    if not views.live(conn, item["assignment_id"], target):
        raise FactoryError(
            "participant_unavailable",
            f"Choose an active participant of this assignment instead of {target!r}.",
        )
    if (
        item["state"] == "discussion"
        and conn.execute(
            "SELECT 1 FROM factory_discussion_members m JOIN factory_discussions d "
            "ON d.id=m.discussion_id WHERE m.participant_id=? AND m.active=1 "
            "AND m.status!='leader' AND d.state='independent'",
            (target,),
        ).fetchone()
    ):
        raise FactoryError(
            "independent_round", f"{target} is preparing a private proposal. Invite after reveal."
        )
    # Rejoining creates a fresh grant. A delayed notice from the old invitation
    # can never acquire the authority of the later one.
    row = conn.execute(
        "UPDATE factory_discussions SET invitations=invitations+1 WHERE id=? AND invitations<32 "
        "RETURNING invitations",
        (item["id"],),
    ).fetchone()
    if not row:
        raise FactoryError(
            "invitation_limit",
            "The invitation limit was reached. Close the discussion and summarize gaps.",
        )
    conn.execute(
        "INSERT INTO factory_discussion_members(discussion_id,participant_id,grant_id,"
        "history_after,active,status) "
        "VALUES(?,?,?,?,1,?) ON CONFLICT(discussion_id,participant_id) DO UPDATE SET "
        "grant_id=excluded.grant_id,active=1,history_after=excluded.history_after",
        (item["id"], target, row[0], history_after, status),
    )


def _last(conn: sqlite3.Connection, item: Json) -> int:
    return int(
        conn.execute(
            "SELECT coalesce(max(published),0) FROM factory_contributions WHERE discussion_id=?",
            (item["id"],),
        ).fetchone()[0]
    )


def _change_roster(conn: sqlite3.Connection, item: Json, args: Json, action: str) -> Json:
    targets = _ids(args, "participants", empty=action == "reveal")
    leader = item["leader_participant_id"]
    active = {m["participant_id"] for m in views.roster(conn, item)}
    boundary = -1
    if action == "invite":
        history = _selector(args, "history", required=True)
        if history not in {"all", "new"}:
            raise FactoryError("invalid_arguments", "Choose history all or new.")
        if history == "new":
            boundary = _last(conn, item)
    changed: list[str] = []
    for target in targets:
        if target == leader and action == "revoke":
            raise FactoryError(
                "leader_required",
                "The Leader remains a participant. Close the discussion to end it.",
            )
        if action == "revoke":
            changed.extend(
                r[0]
                for r in conn.execute(
                    "UPDATE factory_discussion_members SET active=0 WHERE discussion_id=? "
                    "AND participant_id=? AND active=1 RETURNING participant_id",
                    (item["id"], target),
                )
            )
        elif target not in active:
            _grant(conn, item, target, status="participant", history_after=boundary)
            notify(conn, item, target, "reveal" if action == "reveal" else "invite")
            changed.append(target)
    return {
        "text": (
            "Membership unchanged."
            if not changed
            else "Removed access."
            if action == "revoke"
            else "Invitations queued."
        ),
        "discussion_id": item["id"],
        "changed": changed,
    }


def _start(conn: sqlite3.Connection, assignment: Json, args: Json, candidates: list[Json]) -> Json:
    identifier = _identifier(conn, "fdi")
    state = "independent" if candidates else "discussion"
    purpose = _text(args, "purpose", required=True, limit=2000)
    cutoff = ""
    now = utc_now_timestamp()
    if candidates:
        requested = _selector(args, "cutoff")
        try:
            cutoff = canonical_timestamp(
                requested or parse_canonical_timestamp(now) + timedelta(hours=1)
            )
        except ValueError as exc:
            raise FactoryError(
                "invalid_arguments",
                f"Use an ISO 8601 cutoff with an explicit offset instead of {requested!r}.",
            ) from exc
        if cutoff <= now:
            raise FactoryError("invalid_arguments", f"Choose a cutoff after {now}.")
    conn.execute(
        "INSERT INTO factory_discussions(id,assignment_id,purpose,state,cutoff,"
        "brief_revision,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (identifier, assignment["id"], purpose, state, cutoff, assignment["brief_revision"], now),
    )
    source = assignment["source"]
    original = source.get("text") or ""
    gap = source.get("gap") or ("" if original else "Original wording unavailable.")
    if source.get("attachments"):
        gap = (gap + " Only the shared text evidence is available on the Board.").strip()
    conn.execute(
        "INSERT INTO factory_discussion_briefs(discussion_id,brief,original,source_gap,"
        "criteria,evidence) "
        "VALUES(?,?,?,?,?,?)",
        (
            identifier,
            assignment["brief"],
            original,
            gap,
            _text(args, "criteria", required=bool(candidates)),
            _text(args, "evidence"),
        ),
    )
    item = views.discussion(conn, assignment["id"], identifier)
    _grant(conn, item, assignment["leader_participant_id"], status="leader")
    if not candidates:
        return _change_roster(conn, item, args, "open")
    issued = []
    for candidate in candidates:
        participant = assignments.create_participant(
            conn,
            assignment["id"],
            _selector(args, "member_id", required=True),
            purpose=purpose,
            model=candidate["model"],
            thinking_effort=candidate["thinking_effort"],
            instructions=candidate["instructions"],
            independent=True,
        )
        target = participant["id"]
        status = "unavailable" if candidate["problem"] else "invited"
        _grant(conn, item, target, status=status)
        record = {"participant_id": target, "model": candidate["model"], "status": status}
        if candidate["problem"]:
            record["problem"] = candidate["problem"]
            conn.execute(
                "UPDATE factory_participants SET state='failed', outcome=? WHERE id=?",
                (candidate["problem"], target),
            )
        else:
            notify(conn, item, target, "commission")
        issued.append(record)
    queued = any(c["status"] == "invited" for c in issued)
    if not queued:
        conn.execute(
            "UPDATE factory_discussions SET state='closed', ready=1 WHERE id=?", (item["id"],)
        )
    return {
        "queued": queued,
        "text": (
            "No candidate could start. Use available Models or report the gap."
            if not queued
            else "Round commissioned. You will hear back after the last response or cutoff."
        ),
        "discussion_id": identifier,
        "cutoff": cutoff,
        "candidates": issued,
    }


def _reveal(conn: sqlite3.Connection, item: Json, args: Json, *, full: bool) -> Json:
    selected = _ids(args, "entry_ids")
    members = views.roster(conn, item)
    submitted = {p["participant_id"] for p in members if p["status"] == "submitted"}
    proposals = {
        p["id"]: p
        for p in views.submissions(conn, item)
        if p["kind"] == "proposal" and p["author_id"] in submitted
    }
    if set(selected) - proposals.keys():
        raise FactoryError(
            "invalid_revision", "Select proposal revision IDs from read for this round."
        )
    authors = {proposals[key]["author_id"] for key in selected}
    if len(authors) != len(selected):
        raise FactoryError("invalid_revision", "Select one revision per author.")
    invited = {m["participant_id"] for m in members if m["status"] != "leader"}
    gaps = _text(args, "gaps")
    if authors != invited and not gaps.strip():
        raise FactoryError(
            "missing_alternatives",
            "Wait for the round to finish or explain omitted alternatives in gaps.",
        )
    duplicate = views.duplicate_models([proposals[key] for key in selected])
    uncertain = [key for key in selected if not proposals[key]["model"]]
    if (duplicate or uncertain) and not gaps.strip():
        raise FactoryError(
            "model_diversity",
            "The selected Models overlap or are unconfirmed. "
            "Describe the reduced diversity in gaps or request another round.",
        )
    conn.execute(
        "UPDATE factory_discussions SET state='discussion',revealed_at=? WHERE id=?",
        (utc_now_timestamp(), item["id"]),
    )
    conn.execute(
        "UPDATE factory_discussion_briefs SET gaps=? WHERE discussion_id=?", (gaps, item["id"])
    )
    conn.execute(
        "UPDATE factory_discussion_members SET active=0, status=CASE WHEN status='invited' "
        "THEN 'missing' ELSE status END WHERE discussion_id=? AND status!='leader'",
        (item["id"],),
    )
    conn.executemany(
        "UPDATE factory_contributions SET published=? WHERE discussion_id=? AND id=?",
        [(position, item["id"], key) for position, key in enumerate(selected, start=1)],
    )
    result = _change_roster(conn, {**item, "state": "discussion"}, args, "reveal")
    published = views.read(
        conn,
        views.discussion(conn, item["assignment_id"], item["id"]),
        participant_id=item["leader_participant_id"],
        full=full,
    )
    result.update(
        text="Published the selected revisions together.",
        entries=published["entries"],
        next_after=published["next_after"],
        entry_ids=selected,
        duplicate_models=duplicate,
        unconfirmed=uncertain,
    )
    return result


def _contribute(conn: sqlite3.Connection, item: Json, actor: Json, args: Json, action: str) -> Json:
    author = actor["participant"]["id"]
    runtime = actor["execution"]["runtime"]
    member = views.membership(conn, item, author)
    private = action in {"submit", "decline"}
    if private and (
        item["state"] != "independent"
        or member["status"] not in {"invited", "submitted"}
        or utc_now_timestamp() >= item["cutoff"]
    ):
        raise FactoryError(
            "submission_closed",
            "Submit your proposal before cutoff. Use list to see your discussions.",
        )
    if not private and item["state"] != "discussion":
        raise FactoryError(
            "discussion_required",
            "Wait for reveal before sharing feedback. Use list for open discussions.",
        )
    reply_to = _selector(args, "reply_to")
    mentions = _ids(args, "mentions", empty=True) if args.get("mentions") is not None else []
    if private and (reply_to or mentions):
        raise FactoryError(
            "invalid_arguments",
            "A private submission cannot notify other participants. Use post after reveal.",
        )
    recipients = set(mentions)
    for target in recipients:
        views.membership(conn, item, target)
    if reply_to:
        parent = views.published_entry(conn, item, reply_to, member["history_after"])
        if (
            views.live(conn, item["assignment_id"], parent["author_id"])
            and conn.execute(
                "SELECT 1 FROM factory_discussion_members WHERE discussion_id=? "
                "AND participant_id=? AND active=1 AND history_after<?",
                (item["id"], parent["author_id"], parent["published"]),
            ).fetchone()
        ):
            recipients.add(parent["author_id"])
    if not private and not recipients and not reply_to:
        recipients.add(item["leader_participant_id"])
    recipients.discard(author)
    kind = {"submit": "proposal", "verify": "verification"}.get(action, action)
    identifier = _identifier(conn, "fco")
    evidence = _text(args, "evidence", required=action == "verify")
    text = _text(args, "text", required=True)
    conn.execute(
        "INSERT INTO factory_contributions(id,discussion_id,author_id,kind,reply_to,created_at,"
        "published,run_id,model_request_id,model,generation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            identifier,
            item["id"],
            author,
            kind,
            reply_to,
            utc_now_timestamp(),
            None if private else _last(conn, item) + 1,
            runtime["run_id"],
            runtime.get("model_request_id") or "",
            runtime.get("model") or "",
            runtime["generation_id"],
        ),
    )
    conn.execute(
        "INSERT INTO factory_contribution_text(entry_id,text,evidence) VALUES(?,?,?)",
        (identifier, text, evidence),
    )
    if private:
        conn.execute(
            "UPDATE factory_discussion_members SET status=? "
            "WHERE discussion_id=? AND participant_id=?",
            ("submitted" if action == "submit" else "declined", item["id"], author),
        )
        ready(conn, item)
        return {"text": "Saved your private response.", "entry_id": identifier}
    conn.executemany(
        "INSERT INTO factory_mentions(entry_id,participant_id) VALUES(?,?)",
        [(identifier, target) for target in mentions],
    )
    sent = [p for p in sorted(recipients) if notify(conn, item, p, "post", identifier)]
    result: Json = {"text": "Posted to the discussion.", "entry_id": identifier, "notified": sent}
    if len(sent) != len(recipients):
        result["automatic_notice_limit_reached"] = sorted(recipients - set(sent))
    return result


def _act(
    conn: sqlite3.Connection,
    actor: Json,
    args: Json,
    action: str,
    candidates: list[Json],
    *,
    full: bool,
) -> Json:
    current = assignments.active(conn, actor["assignment_id"])
    participant_id = actor["participant"]["id"]
    if not views.live(conn, current["id"], participant_id):
        raise views.unavailable()
    if action in _LEADER and current["leader_participant_id"] != participant_id:
        raise FactoryError(
            "leader_required",
            "Only this assignment's Leader can manage its Board. Use read or post to participate.",
        )
    if action in {"commission", "open"}:
        return _start(conn, current, args, candidates)
    if action == "list":
        return views.discussions(conn, current["id"], participant_id, _selector(args, "after"))
    item = views.discussion(conn, current["id"], _selector(args, "discussion_id", required=True))
    views.membership(conn, item, participant_id)
    if action == "read":
        return views.read(
            conn,
            item,
            participant_id=participant_id,
            after=_selector(args, "after"),
            entry_id=_selector(args, "entry_id"),
            full=full,
        )
    if action == "close":
        conn.execute("UPDATE factory_discussions SET state='closed' WHERE id=?", (item["id"],))
        return {"text": "Closed the discussion."}
    if item["state"] == "closed":
        raise FactoryError(
            "discussion_closed", "This discussion is closed. Use read to inspect published entries."
        )
    if action == "reveal":
        if item["state"] != "independent":
            raise FactoryError(
                "already_published",
                "Already published. Read the entries or start another round.",
            )
        return _reveal(conn, item, args, full=full)
    if action in {"invite", "revoke"}:
        if item["state"] != "discussion":
            raise FactoryError("independent_round", "Choose the discussion roster at reveal.")
        return _change_roster(conn, item, args, action)
    return _contribute(conn, item, actor, args, action)


async def board_tool(service: FactoryExtension, context: ToolContext, arguments: Json) -> Json:
    committed = False

    async def perform() -> Json:
        nonlocal committed
        async with service.lock:
            actor = await service.native.actor(context)
            if not actor.get("assignment_id") or not actor.get("participant"):
                raise FactoryError(
                    "participant_required", "Use the Board in a participating assignment Session."
                )
            action = _selector(arguments, "action", required=True).lower()
            if action not in _ACTIONS:
                raise FactoryError(
                    "invalid_arguments",
                    f"Unknown action {action!r}. Choose from {', '.join(_ACTIONS)}.",
                )
            assignment_id = actor["assignment_id"]
            candidates: list[Json] = []
            if action == "commission":
                if actor["participant"]["id"] != actor["assignment"]["leader_participant_id"]:
                    raise FactoryError(
                        "leader_required",
                        "The assignment Leader commissions proposals. Use read to see your brief.",
                    )
                candidates = await _candidates(service, assignment_id, arguments)
                actor = await service.native.actor(context)
            database = service.records().database

            def handle(conn: sqlite3.Connection) -> Json:
                result = _act(conn, actor, arguments, action, candidates, full=context.programmatic)
                if action in {"submit", "verify"}:
                    assignments.progress(conn, assignment_id)
                elif action not in {"list", "read"}:
                    conn.execute(
                        "UPDATE factory_assignments SET revision=revision+1,updated_at=? "
                        "WHERE id=?",
                        (utc_now_timestamp(), assignment_id),
                    )
                return result

            if action in {"list", "read"}:
                return tool_success({"board": await database.read_async(handle)})
            result = await database.write_async(handle)
            committed = True
            if action in _END_TURN or (action == "commission" and result["queued"]):
                context.request_turn_end()
        await service.assignment_changed(assignment_id)
        return tool_success(result)

    try:
        return await settle_before_cancelling(perform())
    except (FactoryError, ToolContractError) as error:
        if committed:
            return tool_failure(
                "board_refresh",
                "The change was saved. Use list or read to check its state before retrying.",
            )
        code = error.code if isinstance(error, FactoryError) else "invalid_arguments"
        return tool_failure(code, f"Nothing was changed. {error}")
