"""Wakeword command destinations on a Desktop's native connection."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.utils.workers import BoundedWorkerPool
from desktop.wakeword.config import (
    SESSION_BEHAVIOR_ACTIVE,
    SESSION_BEHAVIOR_FIXED,
    CommandAction,
    LiveVoiceAction,
    VoiceConfig,
    VoiceConfigError,
)

if TYPE_CHECKING:
    from desktop.extensions import EventSink
    from desktop.wakeword.controller import VoiceController


class WakewordRouting:
    """Borrow the window's controller, bound to the current connection's origin."""

    read_only_operations = frozenset({"show"})

    def __init__(self, _emit: EventSink) -> None:
        self._worker = BoundedWorkerPool(name="wakeword-routing", max_workers=1)
        self._voice: VoiceController | None = None
        self._origin = ""

    def bind(self, voice: VoiceController, origin: str) -> None:
        self._voice = voice
        self._origin = origin

    async def execute(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._voice is None:
            raise VoiceConfigError("Wakeword routing is unavailable on this Desktop.")
        if operation == "show" and not params:
            return await self._worker.run(self._voice.shared_routing, self._origin)
        if operation == "set" and params:
            return await self._worker.run(self._voice.shared_routing, self._origin, params)
        raise VoiceConfigError("Use show or set for Wakeword routing. Nothing changed.")

    async def disconnected(self) -> None:
        pass

    async def close(self) -> None:
        self._voice = None
        self._worker.shutdown(wait=False)


def routing_changes(config: VoiceConfig, server_url: str, params: dict[str, Any]) -> dict[str, Any]:
    """Translate a sparse destination edit without exposing general Voice settings."""
    if params.keys() - {"phrase", "agent_id", "session_behavior", "session_id", "reset"}:
        raise VoiceConfigError("Only Agent and Session routing can be changed.")
    phrase = params.get("phrase")
    if "phrase" in params and phrase not in config.selected_model_ids:
        raise VoiceConfigError(
            f"Unknown wake phrase {phrase!r}. Use a model id from wakeword show."
        )
    profile = config.profile_for(server_url)
    action = profile.phrase_actions.get(phrase, CommandAction()) if phrase else CommandAction()
    if isinstance(action, LiveVoiceAction):
        raise VoiceConfigError(f"{phrase} controls Live voice. Choose a command phrase.")
    if "reset" in params:
        if params["reset"] is not True or params.keys() - {"phrase", "reset"}:
            raise VoiceConfigError("Reset cannot be combined with a destination.")
        if phrase:
            return {"phrase_actions": {phrase: None}}
        return {"default_agent_id": None, "default_session_behavior": SESSION_BEHAVIOR_ACTIVE}

    destination = {k: v for k, v in params.items() if k != "phrase"}
    if not destination or any(
        not isinstance(v, str) or not v.strip() for v in destination.values()
    ):
        raise VoiceConfigError("Name an Agent or Session destination.")
    if ("session_id" in destination) != (
        destination.get("session_behavior") == SESSION_BEHAVIOR_FIXED
    ):
        raise VoiceConfigError("A fixed Session needs its exact id.")
    if "session_id" in destination and "agent_id" not in destination:
        raise VoiceConfigError("A fixed Session needs its Agent.")
    if "session_behavior" not in destination:
        current = (
            config.effective_action(phrase, server_url)
            if phrase
            else CommandAction(
                profile.default_agent_id,
                profile.default_session_behavior,
                profile.default_session_id,
            )
        )
        if (
            isinstance(current, CommandAction)
            and current.session_id
            and current.agent_id != destination["agent_id"]
        ):
            raise VoiceConfigError("Choose a Session for the new Agent with --session.")
    if not phrase:
        # A phrase can override just one half of the destination. A fixed
        # Session cannot follow a change of owner across that boundary.
        agent = destination.get("agent_id", profile.default_agent_id)
        for model_id in config.selected_model_ids:
            override = profile.phrase_actions.get(model_id)
            if not isinstance(override, CommandAction):
                continue
            if (
                destination.get("session_id")
                and override.session_behavior is None
                and override.agent_id
                and override.agent_id != agent
            ) or (
                override.session_id and not override.agent_id and agent != profile.default_agent_id
            ):
                raise VoiceConfigError(
                    f"{model_id} would use another Agent's fixed Session. "
                    f"Set a rule for --phrase {model_id} first, such as --session active."
                )
        return {f"default_{key}": value for key, value in destination.items()}
    updated = action.to_dict()
    if "session_behavior" in destination:
        updated.pop("session_id")
    return {"phrase_actions": {phrase: {**updated, **destination}}}


def routing_status(status: dict[str, Any]) -> dict[str, Any]:
    """Expose destinations, not recording metadata or microphone settings."""
    active = {item["model_id"]: item["problem"] for item in status["phrases"]}
    return {
        "state": status["state"],
        "error_code": status["error_code"],
        "default_agent_id": status["default_agent_id"],
        "default_session_behavior": status["default_session_behavior"],
        "default_session_id": status["default_session_id"],
        "phrases": [
            {
                "model_id": item["model_id"],
                "label": item["label"],
                "active": item["model_id"] in active,
                "action": item["action"],
                "effective": item["effective"],
                "problem": active.get(item["model_id"]),
            }
            for item in status["selected_phrases"]
        ],
    }
