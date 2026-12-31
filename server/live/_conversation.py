"""Bind one voice conversation to one independently running Chat at a time."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.model_tasks.live import (
    LiveStartRejected,
    live_failure,
    live_success,
    live_tool_withdrawn,
)
from core.model_tasks.live_intent import LiveIntent, LiveIntentError, interpret_live_request
from core.secrets.agent_secrets import SecretMasker
from core.tools.live import TOOL_LIVE_SESSION
from core.utils.workers import settle_before_cancelling
from server.live._context import LiveToolError, RpcInvoker
from server.live._tools import action_update
from server.live._work_context import link_voice_session, unlink_voice_session, work_context
from server.live._work_delivery import active_work_id, stop_work, submit_work
from server.live._work_target import (
    ConversationUnavailable,
    WorkTarget,
    check_global_agent,
    discard_unused_work_target,
    resolve_work_target,
    spoken_chat_matches,
    spoken_name,
    validate_work_target,
)
from server.rpc.errors import RpcError

JsonObject = dict[str, Any]
_UNAVAILABLE = "The requested chat is unavailable or ambiguous. Select the chat in the app."


@dataclass(frozen=True)
class WorkSelection:
    """A Chat pin or the global assistant policy. Status must never create a Session."""

    state: Any
    agent_id: str
    session_id: str | None = None
    generation_id: str | None = None
    mode: str = "fixed"

    async def check(self) -> bool:
        if self.session_id is None:
            return await check_global_agent(self.state, self.agent_id, mode=self.mode)
        try:
            await self.resolve(check_only=True)
        except ConversationUnavailable:
            return False
        return True

    async def resolve(self, *, starting: bool = False, check_only: bool = False) -> WorkTarget:
        return await resolve_work_target(
            self.state,
            agent_id=self.agent_id,
            session_id=self.session_id,
            generation_id=self.generation_id,
            mode=self.mode,
            global_start=starting and self.session_id is None,
            check_only=check_only,
        )


class WorkConversation:
    """The voice Session reads work context. Only deliberate input goes back to Chat."""

    def __init__(
        self,
        state: Any,
        rpc: RpcInvoker,
        target: WorkTarget,
        *,
        active: Callable[[], bool],
        report: Callable[[JsonObject], None],
    ) -> None:
        self._state = state
        self._runtime = state.runtime
        self.approvals_snapshot: Callable[[], JsonObject] = (
            self._runtime.chat_run_manager.approvals_snapshot
        )
        self._rpc = rpc
        self._target = target
        self._previous: WorkTarget | None = None
        self._active = active
        self._report = report
        self._voice_id = ""
        self._voice_generation = ""

    @property
    def work(self) -> JsonObject:
        target = self._target
        return {
            "agent_id": target.agent_id,
            "session_id": target.session_id,
            "agent_name": target.agent_name,
            "title": target.title,
            "generation_id": target.generation_id,
        }

    def active_run_id(self) -> str | None:
        return active_work_id(self._runtime, self._target)

    def focus_generation(self) -> str:
        return self._target.generation_id

    def focus_key(self) -> tuple[str, str]:
        return self._target.agent_id, self._target.session_id

    async def validate_focus(self) -> bool:
        target = self._target
        try:
            await validate_work_target(self._runtime, target)
        except ConversationUnavailable:
            return False
        return self._active() and (target.address, target.generation_id) == (
            self._target.address,
            self._target.generation_id,
        )

    async def prepare(
        self, voice_session_id: str, masker: SecretMasker, *, max_tokens: int | None = None
    ) -> str:
        try:
            self._target, _ = await validate_work_target(self._runtime, self._target)
            context = await work_context(
                self._runtime,
                self._target,
                masker,
                max_chars=24000,
                include_previous=True,
                max_tokens=max_tokens,
            )
            self._voice_generation = await link_voice_session(
                self._runtime, voice_session_id, self._target
            )
            self._voice_id = voice_session_id
            return context
        except ConversationUnavailable as exc:
            raise LiveStartRejected("conversation_unavailable") from exc

    def _check_active(self) -> None:
        if not self._active() or live_tool_withdrawn():
            raise LiveToolError("tool_stopped", "Nothing was done. The request was withdrawn.")

    async def _switch(self, target: WorkTarget, masker: SecretMasker) -> str:
        """Load the new snapshot before committing. Mixed calls are never recalled."""
        current = self._target
        changed = (target.address, target.generation_id) != (current.address, current.generation_id)

        async def commit() -> None:
            # The work lock serializes switches. Once admitted, revoke the link
            # and move the focus together even if cancellation arrives during I/O.
            self._check_active()
            if self._voice_generation:
                await unlink_voice_session(self._runtime, self._voice_id, self._voice_generation)
                self._voice_generation = ""
            self._previous, self._target = current, target

        try:
            self._check_active()
            context = await work_context(self._runtime, target, masker, max_chars=8000)
            if changed:
                await settle_before_cancelling(commit())
            else:
                self._check_active()
                self._target = target
            return context
        finally:
            if (
                changed
                and target is not self._target
                and target.created
                and target is not self._previous
            ):
                await discard_unused_work_target(self._state, target)

    async def focus(self, selection: JsonObject, masker: SecretMasker) -> str | None:
        try:
            target = await resolve_work_target(self._state, **selection)
            return await self._switch(target, masker)
        except ConversationUnavailable, LiveToolError:
            return None

    async def _spoken_target(self, name: str) -> WorkTarget:
        key = spoken_name(name)
        if not key:
            raise ConversationUnavailable()
        if key == "previous":
            if self._previous is None:
                raise ConversationUnavailable()
            previous, _ = await validate_work_target(self._runtime, self._previous)
            return previous
        agents = await self._rpc("agent.list", {})
        matches = [
            WorkSelection(self._state, agent["id"], mode="active")
            for agent in agents["agents"]
            if key == spoken_name(agent.get("name") or agent.get("display_name") or agent["id"])
        ]
        matches.extend(
            WorkSelection(self._state, agent_id, session_id, generation)
            for agent_id, session_id, generation in await spoken_chat_matches(self._runtime, key)
        )
        if len(matches) != 1:
            raise ConversationUnavailable()
        self._check_active()
        return await matches[0].resolve()

    async def handle(
        self,
        arguments: JsonObject | None,
        *,
        request: str | None,
        recent: str,
        expected_run_id: str | None,
        masker: SecretMasker,
    ) -> JsonObject | None:
        """Return a Live Tool result, or None to use the call owner's hangup path."""
        intent: LiveIntent | None = None
        try:
            self._check_active()
            if arguments is None:
                self._target, agent = await validate_work_target(self._runtime, self._target)
                intent = await interpret_live_request(
                    self._runtime,
                    agent=agent,
                    voice_session_id=self._voice_id,
                    request=request,
                    recent=recent,
                )
            else:
                # The relay Tool contract has already validated the action and its fields.
                safe = masker.mask_unbound(arguments)
                if safe.get("target") != arguments.get("target"):
                    raise ConversationUnavailable()
                intent = LiveIntent(**safe)
            self._check_active()
            if intent.action == "end_call":
                # The call owner executes and reports the actual end_call Tool.
                return None
            content = await self._execute(intent, masker, expected_run_id)
            receipt = {"status": "Read the current chat.", "switch": "Selected the chat."}.get(
                intent.action, content
            )
            self._report_action(intent, masker, True, receipt)
            return live_success(content)
        except LiveIntentError:
            return live_failure("unclear_request", "Nothing was done. Ask the user to clarify.")
        except ConversationUnavailable, RpcError:
            if intent is not None:
                self._report_action(intent, masker, False, _UNAVAILABLE)
            return live_failure("conversation_unavailable", _UNAVAILABLE)
        except LiveToolError as exc:
            if intent is not None:
                self._report_action(intent, masker, False, exc.message)
            return live_failure(exc.code, exc.message)

    async def _execute(
        self, intent: LiveIntent, masker: SecretMasker, expected_run_id: str | None
    ) -> str:
        target = self._target
        if intent.action == "clarify":
            return intent.text or "No action needed. Continue the conversation."
        if intent.action == "switch":
            return await self._switch(await self._spoken_target(intent.target), masker)
        if intent.action == "status":
            self._target, _ = await validate_work_target(self._runtime, target)
            return await work_context(self._runtime, self._target, masker, max_chars=8000)
        if intent.action == "stop":
            return await stop_work(
                self._runtime, target, rpc=self._rpc, expected_run_id=expected_run_id
            )
        if intent.action in ("ask", "steer", "queue"):
            return await submit_work(
                self._runtime, target, intent.text, steer=intent.action != "queue", rpc=self._rpc
            )
        raise LiveToolError("unknown_action", "Nothing was done. Choose a listed action.")

    def _report_action(
        self, intent: LiveIntent, masker: SecretMasker, ok: bool, receipt: str
    ) -> None:
        target = self._target
        arguments = {"action": intent.action}
        for key, value in (("text", intent.text), ("target", intent.target)):
            if value:
                arguments[key] = masker.mask_unbound(value)
        label = masker.mask_unbound(target.title or target.agent_name)
        self._report(
            action_update(
                TOOL_LIVE_SESSION,
                arguments,
                ok=ok,
                text=masker.mask_unbound(receipt),
                masker=masker,
                links=[
                    {
                        "ref": "work",
                        "kind": "session",
                        "agent_id": target.agent_id,
                        "session_id": target.session_id,
                        "generation_id": target.generation_id,
                        "label": masker.guard_slice(label, 0, 160),
                    }
                ],
            )
        )
