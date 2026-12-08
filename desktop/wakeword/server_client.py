"""Voice command calls on top of the Desktop speech server client.

:class:`VoiceServerClient` extends :class:`desktop.speech.server_client.SpeechServerClient`
(readiness, preparation, transcription, upload budget) with the operations a
spoken command needs after transcription: Agent lookup, Session resolution,
wakeword command execution and Chat submission. Failures raise typed errors with
these codes:

- ``target_agent_unavailable``: an unknown Agent or any other ``agent.get``
  refusal; any RPC refusal with ``agent_not_found`` maps to it as well.
- ``session_resolution_failed``: ``session.list`` or ``session.get`` failed.
- ``fixed_session_unavailable``: the fixed Session of a command does not exist
  for its Agent (deleted, archived, or moved to another Agent).
- ``send_failed``: ``chat.stream`` refused the command.
- ``wakeword_result_unknown``: a wakeword command received no usable outcome.

A command for a new Session is sent with ``new_session``: the server creates
the Session together with the command's Run, so a refused command leaves no
empty Session behind.

Retries: ``agent.get``, ``session.list`` and ``session.get`` are idempotent reads and make up to
:data:`MAX_ATTEMPTS` attempts. Both mutation calls make one attempt: after a lost
response a wakeword action or Chat submission may already have happened.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, override

if TYPE_CHECKING:
    import httpx

from desktop.speech.server_client import (
    MAX_ATTEMPTS,
    RPC_TIMEOUT_SECONDS,
    SpeechServerClient,
    SpeechServerError,
    SpeechServerInvalidResponse,
    SpeechServerRejected,
    SpeechServerUnreachable,
    inference_timeout,
)
from desktop.wakeword.config import (
    SESSION_BEHAVIOR_FIXED,
    SESSION_BEHAVIOR_NEW,
    SESSION_BEHAVIORS,
)

ERROR_TARGET_AGENT_UNAVAILABLE = "target_agent_unavailable"
ERROR_SESSION_RESOLUTION_FAILED = "session_resolution_failed"
ERROR_FIXED_SESSION_UNAVAILABLE = "fixed_session_unavailable"
ERROR_SEND_FAILED = "send_failed"
ERROR_WAKEWORD_RESULT_UNKNOWN = "wakeword_result_unknown"

_RPC_AGENT_NOT_FOUND = "agent_not_found"
_SPEECH_INPUT_ORIGIN = "speech_transcription"


@dataclass(frozen=True)
class WakewordResult:
    ok: bool
    message: str
    notification_failed: bool = False


class VoiceServerClient(SpeechServerClient):
    """Typed, retrying access to one vBot server for Voice commands."""

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        """Return the server's ``agent.get`` result for one Agent.

        An unknown Agent or any other refusal raises
        :class:`SpeechServerRejected` with ``target_agent_unavailable``.
        """
        return self._rpc(
            "agent.get",
            {"id": agent_id},
            error_code=ERROR_TARGET_AGENT_UNAVAILABLE,
            attempts=MAX_ATTEMPTS,
        )

    def check_fixed_session(self, agent_id: str, session_id: str) -> None:
        """Confirm that ``session_id`` is a live Session of ``agent_id``.

        A missing Session raises :class:`SpeechServerRejected` with
        ``fixed_session_unavailable``; a failed read ``session_resolution_failed``.
        """
        result = self._rpc(
            "session.get",
            {"agent_id": agent_id, "session_id": session_id},
            error_code=ERROR_SESSION_RESOLUTION_FAILED,
            attempts=MAX_ATTEMPTS,
        )
        if "session" in result and result["session"] is None:
            raise SpeechServerRejected(
                ERROR_FIXED_SESSION_UNAVAILABLE, "The fixed Session does not exist"
            )
        session = result.get("session")
        if not isinstance(session, Mapping) or session.get("id") != session_id:
            raise SpeechServerInvalidResponse(
                ERROR_SESSION_RESOLUTION_FAILED, "session.get did not return the requested Session"
            )

    def resolve_session(
        self, agent_id: str, session_behavior: str, session_id: str | None = None
    ) -> str | None:
        """Return the Session a command for ``agent_id`` is sent to; ``None`` is a new one.

        ``new`` always starts a new Session. ``fixed`` uses ``session_id`` once
        :meth:`check_fixed_session` confirmed it, never a replacement. ``active``
        uses the Agent's current Session; an Agent without one uses its most
        recently active conversation Session (subagent, reflection and
        scheduled Sessions excluded), and a new Session when it has none. A new
        Session is created by :meth:`send_command`, not here.
        """
        if session_behavior not in SESSION_BEHAVIORS:
            raise ValueError(f"Unknown Session behavior: {session_behavior}")
        if session_behavior == SESSION_BEHAVIOR_NEW:
            return None
        if session_behavior == SESSION_BEHAVIOR_FIXED:
            if session_id is None:
                raise ValueError("A fixed Session behavior needs a Session id")
            self.check_fixed_session(agent_id, session_id)
            return session_id
        current_session_id = _non_empty_string(self.get_agent(agent_id).get("current_session_id"))
        if current_session_id is not None:
            return current_session_id
        listed = self._rpc(
            "session.list",
            {
                "agent_id": agent_id,
                "limit": 1,
                "include_subagents": False,
                "include_memory_reflections": False,
                "include_skill_reflections": False,
                "include_cron": False,
                "include_channels": False,
            },
            error_code=ERROR_SESSION_RESOLUTION_FAILED,
            attempts=MAX_ATTEMPTS,
        )
        sessions = listed.get("sessions")
        if not isinstance(sessions, list):
            raise SpeechServerInvalidResponse(
                ERROR_SESSION_RESOLUTION_FAILED, "session.list returned no Session list"
            )
        return _newest_session_id(sessions)

    def try_wakeword_command(
        self, agent_id: str, session_id: str | None, text: str
    ) -> WakewordResult | None:
        """Execute a matching configured command. Only a definite miss goes to Chat."""
        try:
            result = self._rpc(
                "voice.wakeword_command",
                {"agent_id": agent_id, "session_id": session_id, "content": text},
                error_code=ERROR_WAKEWORD_RESULT_UNKNOWN,
                attempts=1,
                timeout=inference_timeout(),
            )
        except SpeechServerRejected as exc:
            if exc.rpc_code == "method_not_found":
                return None  # An older server cannot have executed the command.
            raise
        except SpeechServerUnreachable as exc:
            raise SpeechServerError(ERROR_WAKEWORD_RESULT_UNKNOWN, "No wakeword result") from exc
        if result.get("handled") is False:
            return None
        ok = result.get("ok")
        message = _non_empty_string(result.get("message"))
        notification_failed = result.get("notification_failed", False)
        if (
            result.get("handled") is not True
            or not isinstance(ok, bool)
            or message is None
            or not isinstance(notification_failed, bool)
        ):
            raise SpeechServerInvalidResponse(
                ERROR_WAKEWORD_RESULT_UNKNOWN, "Invalid wakeword result"
            )
        return WakewordResult(ok, message, notification_failed)

    def send_command(self, agent_id: str, session_id: str | None, text: str) -> str:
        """Send the command text as a spoken Chat message (one attempt); return its Session.

        ``session_id`` ``None`` sends it for a new Session, which the server
        creates with the message and, for an Identity Agent, makes current.
        """
        target: dict[str, Any] = (
            {"new_session": {}} if session_id is None else {"session_id": session_id}
        )
        result = self._rpc(
            "chat.stream",
            {
                "agent_id": agent_id,
                **target,
                "content": text,
                "input_origin": _SPEECH_INPUT_ORIGIN,
            },
            error_code=ERROR_SEND_FAILED,
            attempts=1,
        )
        sent_to = _non_empty_string(result.get("session_id")) or session_id
        if sent_to is None:
            raise SpeechServerInvalidResponse(
                ERROR_SEND_FAILED, "chat.stream returned no Session id for the new Session"
            )
        return sent_to

    @override
    def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        error_code: str,
        attempts: int,
        timeout: float | httpx.Timeout = RPC_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        try:
            return super()._rpc(
                method, params, error_code=error_code, attempts=attempts, timeout=timeout
            )
        except SpeechServerRejected as exc:
            if exc.rpc_code != _RPC_AGENT_NOT_FOUND:
                raise
            if exc.error_code == ERROR_TARGET_AGENT_UNAVAILABLE:
                raise
            raise SpeechServerRejected(
                ERROR_TARGET_AGENT_UNAVAILABLE,
                str(exc),
                status_code=exc.status_code,
                rpc_code=exc.rpc_code,
            ) from exc


def _newest_session_id(sessions: list[Any]) -> str | None:
    """Return the id of the most recently active listed Session."""
    candidates = [
        (str(session.get("last_active_at") or ""), session_id)
        for session in sessions
        if isinstance(session, Mapping)
        and (session_id := _non_empty_string(session.get("id"))) is not None
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate[0])[1]


def _non_empty_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None
