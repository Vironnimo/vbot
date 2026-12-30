"""Durable delivery contracts through CronService, without a platform or Model."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.automation import _cron_notifications as cron_notifications
from core.automation import _cron_timing as cron_timing
from core.automation._cron_delivery import CHAT_MESSAGE_MAX_CHARS, DeliveryTarget
from core.automation.cron import (
    CronDelivery,
    CronDurabilityError,
    CronFailureAlert,
    CronJobValidationError,
    CronStorageError,
)
from core.channels import ChannelError
from core.database import DatabaseUnavailableError
from core.runs import RunStatus
from tests.core.automation.cron_test_support import (
    FakeChats,
    fail_cron_sync,
    make_service,
    scripted_runs,
)

_CHAT = CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat-42", thread_id="7")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["offline", "unsent", "throttled", "uncertain", "interrupted"])
async def test_notifications_survive_restart_without_repeating_a_completed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    now = cron_timing._utc_now()
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: now)
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        remaining_runs=1,
        delivery=_CHAT,
    )
    scripted_runs(trigger, (RunStatus.COMPLETED, "The result."))
    if failure == "offline":
        service.set_chat_delivery(None)
    else:
        send_error = (
            asyncio.CancelledError()
            if failure == "interrupted"
            else ChannelError(
                "Transport unavailable",
                possibly_delivered=failure == "uncertain",
                retryable=failure == "throttled",
                retry_after=172800 if failure == "throttled" else None,
            )
        )
        monkeypatch.setattr(chats, "send", AsyncMock(side_effect=send_error))
    assert (await service._execution._trigger_job_run(job)).succeeded
    if failure == "interrupted":
        with pytest.raises(asyncio.CancelledError):
            await service._notifications.flush()
    else:
        await service._notifications.flush()
    assert service.get_job(job.id).status == "completed"
    assert service.get_job(job.id).delivery_progress()["waiting"] == 1
    assert trigger.trigger_run.await_count == 1
    await service.aclose()

    # The finished job stays history; its pending delivery still completes independently.
    with pytest.raises(CronJobValidationError):
        await service.update_job(job.id, delivery=CronDelivery(kind="none"))
    # An epoch-seconds retry time of earlier builds is an unknown field: kept, never read.
    jobs_file = tmp_path / "cron" / "jobs.json"
    stored = json.loads(jobs_file.read_text(encoding="utf-8"))
    stored["jobs"][0]["notifications"][0]["retry_at"] = 4102444800.0
    jobs_file.write_text(json.dumps(stored), encoding="utf-8")
    recovered, recovered_trigger = make_service(tmp_path)
    recovered_chats = FakeChats()
    recovered.set_chat_delivery(recovered_chats)
    retry = now + timedelta(seconds=172800 if failure == "throttled" else 30)
    if failure == "offline":
        now = retry
        delivered = asyncio.Event()
        original_send = recovered_chats.send

        async def send(
            channel_id: str, message: str, platform_target: str, **kwargs: str | None
        ) -> None:
            await original_send(channel_id, message, platform_target, **kwargs)
            delivered.set()

        monkeypatch.setattr(recovered_chats, "send", send)
        recovered.start()
        await asyncio.wait_for(delivered.wait(), timeout=1)
    else:
        recovered.list_jobs()
        if failure in {"unsent", "throttled"}:
            now = retry - timedelta(seconds=1)
            await recovered._notifications.flush()
            assert recovered_chats.sent == []
        now = retry
    await recovered._notifications.flush()
    if failure in {"uncertain", "interrupted"}:
        assert recovered_chats.sent == []
        assert recovered.get_job(job.id).delivery_progress()["uncertain"] == 1
        alert = recovered.get_job(job.id).unread_alert
        assert alert is not None and alert.kind == "delivery"
        await recovered.retry_delivery(job.id)
        # Retrying after checking the chat answers the alert.
        assert recovered.get_job(job.id).unread_alert is None
        kept = json.loads(jobs_file.read_text(encoding="utf-8"))["jobs"][0]["notifications"]
        assert (kept[0]["retry_at"], kept[0]["retry_after_at"]) == (4102444800.0, None)
        await recovered._notifications.flush()
    assert recovered_chats.sent == [("tg-main", "The result.", "chat-42", "7")]
    assert recovered.get_job(job.id).delivery_progress()["waiting"] == 0
    assert recovered.get_job(job.id).last_delivered_at
    assert recovered_trigger.trigger_run.await_count == 0
    await recovered._notifications.flush()
    assert len(recovered_chats.sent) == 1
    persisted = json.loads(jobs_file.read_text(encoding="utf-8"))
    assert "notifications" not in persisted["jobs"][0]
    await recovered.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [CronStorageError("disk"), CronDurabilityError(), DatabaseUnavailableError("busy")]
)
async def test_failure_alerts_retry_after_stop_and_a_failed_claim_never_sends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    service.set_chat_delivery(None)
    scripted_runs(trigger, *[(RunStatus.FAILED, "")] * 5)
    for _ in range(5):
        await service._execution._trigger_job_run(job)
    assert service.get_job(job.id).status == "failed"
    assert service.get_job(job.id).delivery_progress()["waiting"] == 2
    service.set_chat_delivery(chats)
    await service.retry_delivery(job.id)
    save = service._save_jobs_async
    with monkeypatch.context() as patch:
        patch.setattr(service, "_save_jobs_async", AsyncMock(side_effect=error))
        await service._notifications.flush()
    assert chats.sent == []
    # Once the disk recovers, both alerts remain; no extra Model call is needed.
    await save()
    await service._notifications.flush()
    assert len(chats.sent) == 2
    assert "failed twice" in chats.sent[0][1]
    assert "stopped after 5" in chats.sent[1][1]
    assert trigger.trigger_run.await_count == 5
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["delete", "agent", "platform"])
async def test_a_destination_changed_while_its_notification_claim_saves_prevents_the_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    scripted_runs(trigger, (RunStatus.COMPLETED, "The result."))
    assert (await service._execution._trigger_job_run(job)).succeeded
    claimed, finish_claim = asyncio.Event(), asyncio.Event()
    save = service._save_jobs_async

    async def save_claim() -> None:
        await save()
        if not claimed.is_set():
            claimed.set()
            await finish_claim.wait()

    monkeypatch.setattr(service, "_save_jobs_async", save_claim)
    delivery = asyncio.create_task(service._notifications.flush())
    await claimed.wait()
    try:
        if change == "delete":
            await service.delete_job(job.id)
        elif change == "agent":
            chats.owners["tg-main"] = "agent-two"
        else:
            chats.platforms["tg-main"] = "discord"
    finally:
        finish_claim.set()
    await delivery
    if change == "delete":
        assert service.list_jobs() == []
    else:
        [pending] = service.get_job(job.id).notifications
        assert pending.state == "pending"
        assert pending.error is not None
    assert chats.sent == [] and chats.notes == []
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_platform_binding_survives_restart_and_only_reselection_binds_future_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    assert job.delivery is not None and job.delivery.platform == "telegram"
    scripted_runs(trigger, (RunStatus.COMPLETED, "Original platform."))
    await service._execution._trigger_job_run(job)
    await service.aclose()
    jobs_file = tmp_path / "cron" / "jobs.json"
    if legacy:
        stored = json.loads(jobs_file.read_text(encoding="utf-8"))
        stored["jobs"][0]["delivery"].pop("platform")
        stored["jobs"][0]["notifications"][0].pop("platform")
        jobs_file.write_text(json.dumps(stored), encoding="utf-8")

    recovered, recovered_trigger = make_service(tmp_path)
    chats.platforms["tg-main"] = "discord"
    recovered.set_chat_delivery(chats)
    recovered.list_jobs()
    await recovered.update_job(job.id, prompt="Unrelated edit")
    await recovered.retry_delivery(job.id)
    await recovered._notifications.flush()
    assert chats.sent == []
    [pending] = recovered.get_job(job.id).notifications
    assert pending.platform == (None if legacy else "telegram")
    assert pending.state == "pending" and pending.error is not None
    rebound = await recovered.update_job(job.id, delivery=_CHAT)
    assert rebound.delivery is not None and rebound.delivery.platform == "discord"
    scripted_runs(recovered_trigger, (RunStatus.COMPLETED, "Reselected platform."))
    await recovered._execution._trigger_job_run(rebound)
    await recovered._notifications.flush()
    assert [text for _, text, *_ in chats.sent] == ["Reselected platform."]
    [retained] = recovered.get_job(job.id).notifications
    assert retained.id == pending.id and retained.platform == pending.platform
    await recovered.aclose()

    # Restart preserves both independent bindings. Retry never rebinds old mail.
    again, _ = make_service(tmp_path)
    chats.platforms["tg-main"] = "telegram"
    again.set_chat_delivery(chats)
    assert again.get_job(job.id).delivery == rebound.delivery
    await again.retry_delivery(job.id)
    await again._notifications.flush()
    assert [text for _, text, *_ in chats.sent] == (
        ["Reselected platform."] if legacy else ["Reselected platform.", "Original platform."]
    )
    await again.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_whatsapp_notifications_wait_for_their_original_account_after_a_restart(
    tmp_path: Path, legacy: bool
) -> None:
    service, trigger = make_service(tmp_path)
    first = "self" if legacy else "wa_first"
    chats = FakeChats(
        owners={"wa": "agent-one"}, platforms={"wa": "whatsapp"}, whatsapp_routes={"wa": first}
    )
    service.set_chat_delivery(chats)
    selection = CronDelivery(kind="chat", channel_id="wa", platform_target="self")
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=selection,
    )
    assert job.delivery is not None and "whatsapp_route" not in job.delivery.to_dict()
    scripted_runs(trigger, (RunStatus.COMPLETED, "First account."))
    await service._execution._trigger_job_run(job)
    await service.aclose()
    if legacy:
        path = tmp_path / "cron" / "jobs.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        del data["jobs"][0]["delivery"]["whatsapp_route"]
        del data["jobs"][0]["notifications"][0]["whatsapp_route"]
        assert data["jobs"][0]["notifications"][0]["platform_target"] == "self"
        path.write_text(json.dumps(data), encoding="utf-8")

    recovered, trigger = make_service(tmp_path)
    chats.whatsapp_routes["wa"] = "wa_second"
    recovered.set_chat_delivery(chats)
    # Finishing another Run and retrying an older snapshot while B is connected
    # leave both messages on A's route, even for an old catalog with only "self".
    existing = await recovered.update_job(job.id, prompt="Check again")
    scripted_runs(trigger, (RunStatus.COMPLETED, "Still first."), (RunStatus.COMPLETED, "Second."))
    await recovered._execution._trigger_job_run(existing)
    selected = await recovered.update_job(job.id, delivery=selection)
    await recovered._execution._trigger_job_run(selected)
    await recovered._notifications.flush()
    assert chats.sent == [("wa", "Second.", "wa_second", None)]
    assert len(recovered.get_job(job.id).notifications) == 2
    chats.whatsapp_routes["wa"] = first
    await recovered.retry_delivery(job.id)
    await recovered._notifications.flush()
    target = "whatsapp:self" if legacy else first
    assert chats.sent[1:] == [
        ("wa", "First account.", target, None),
        ("wa", "Still first.", target, None),
    ]
    assert [entry[1] for entry in chats.notes] == ["wa_second", target, target]
    assert recovered.get_job(job.id).notifications == ()
    await recovered.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_explicit_retry_reselects_only_platform_blocked_unsent_messages_of_completed_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats(owners={"tg-main": "agent-one", "unchanged": "agent-one"})
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        remaining_runs=1,
        delivery=_CHAT,
    )
    scripted_runs(trigger, (RunStatus.COMPLETED, "Retained result."))
    await service._execution._trigger_job_run(job)
    await service.aclose()
    jobs_file = tmp_path / "cron" / "jobs.json"
    stored = json.loads(jobs_file.read_text(encoding="utf-8"))
    [notification] = stored["jobs"][0]["notifications"]
    if legacy:
        notification.pop("platform")
    # Other snapshots must keep both their destinations and delivery certainty.
    stored["jobs"][0]["notifications"] += [
        {**notification, "id": "healthy", "channel_id": "unchanged", "platform": "telegram"},
        {**notification, "id": "uncertain", "state": "uncertain"},
    ]
    jobs_file.write_text(json.dumps(stored), encoding="utf-8")
    recovered, recovered_trigger = make_service(tmp_path)
    chats.platforms["tg-main"] = "discord"
    recovered.set_chat_delivery(chats)
    before = recovered.get_job(job.id)
    selected = CronDelivery(
        kind="chat", channel_id="tg-main", platform_target="selected-chat", platform="discord"
    )
    with pytest.raises(CronJobValidationError):
        await recovered.retry_delivery(
            job.id,
            delivery=CronDelivery(
                kind="chat",
                channel_id="tg-main",
                platform_target="stale-choice",
                platform="telegram",
            ),
        )
    with monkeypatch.context() as patch:
        patch.setattr(
            recovered, "_save_jobs_async", AsyncMock(side_effect=CronStorageError("disk"))
        )
        with pytest.raises(CronStorageError):
            await recovered.retry_delivery(job.id, delivery=selected)
    assert recovered.get_job(job.id).notifications == before.notifications
    if legacy:
        with monkeypatch.context() as interrupted:
            fail_cron_sync(interrupted, tmp_path)
            with pytest.raises(CronDurabilityError) as changed:
                await recovered.retry_delivery(job.id, delivery=selected)
            assert changed.value.result == 1
    else:
        assert await recovered.retry_delivery(job.id, delivery=selected) == 1
    repaired = recovered.get_job(job.id)
    assert repaired.status == "completed" and repaired.delivery == before.delivery
    assert repaired.notifications[1:] == before.notifications[1:]
    assert repaired.notifications[0].platform == "discord"
    assert repaired.notifications[0].platform_target == "selected-chat"
    await recovered._notifications.flush()
    assert [(channel, target) for channel, _, target, _ in chats.sent] == [
        ("tg-main", "selected-chat"),
        ("unchanged", "chat-42"),
    ]
    assert recovered_trigger.trigger_run.await_count == 0
    assert [item.state for item in recovered.get_job(job.id).notifications] == ["uncertain"]
    await recovered.aclose()


@pytest.mark.asyncio
async def test_retry_only_owns_admitted_changes_and_keeps_new_messages_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    scripted_runs(trigger, (RunStatus.COMPLETED, "Original."))
    await service._execution._trigger_job_run(job)
    original = service.get_job(job.id).notifications
    started = asyncio.Event()

    async def retry() -> None:
        started.set()
        await service.retry_delivery(job.id)

    async with service._edits:
        task = asyncio.create_task(retry())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert service.get_job(job.id).notifications == original

    target = DeliveryTarget.capture(job)

    async def fail_after_staging() -> None:
        service._notifications.stage(service._jobs[job.id], "Arrived during save.", target=target)
        raise CronStorageError("disk")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_save_jobs_async", fail_after_staging)
        with pytest.raises(CronStorageError):
            await service.retry_delivery(job.id)
    assert [item.text for item in service.get_job(job.id).notifications] == [
        "Original.",
        "Arrived during save.",
    ]
    # A lookup can yield long enough for the bounded backlog to evict every
    # repair candidate. Report no repair, preserving the new messages.
    chats.platforms["tg-main"] = "discord"
    get_channel = chats.get_channel
    lookups = 0

    async def overflow(channel_id: str):
        nonlocal lookups
        lookups += 1
        if lookups == 2:
            service._notifications.stage(service._jobs[job.id], "Replaced backlog.", target=target)
        return await get_channel(channel_id)

    monkeypatch.setattr(cron_notifications, "MAX_RETAINED_NOTIFICATIONS", 1)
    monkeypatch.setattr(chats, "get_channel", overflow)
    with pytest.raises(CronJobValidationError):
        await service.retry_delivery(job.id, delivery=_CHAT)
    assert [item.text for item in service.get_job(job.id).notifications] == ["Replaced backlog."]
    await service.aclose()


@pytest.mark.asyncio
async def test_slow_delivery_never_holds_a_cron_run_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    entered, release = asyncio.Event(), asyncio.Event()
    original_send = chats.send

    async def send(
        channel_id: str, message: str, platform_target: str, **kwargs: str | None
    ) -> None:
        entered.set()
        await release.wait()
        await original_send(channel_id, message, platform_target, **kwargs)

    monkeypatch.setattr(chats, "send", send)
    service._run_slots = asyncio.Semaphore(1)
    service.start()
    try:
        job = await service.create_job(
            agent_id="agent-one",
            prompt="Check",
            schedule_type="interval",
            interval_seconds=60,
            delivery=_CHAT,
        )
        scripted_runs(trigger, (RunStatus.COMPLETED, "First."), (RunStatus.COMPLETED, "Second."))
        assert (await service._execution._trigger_job_run(job)).succeeded
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert (
            await asyncio.wait_for(service._execution._trigger_job_run(job), timeout=1)
        ).succeeded
        assert trigger.trigger_run.await_count == 2 and chats.sent == []
    finally:
        release.set()
        await service._notifications.flush()
        await service.aclose()
    assert [text for _, text, *_ in chats.sent] == ["First.", "Second."]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["stopped-channel", "preparation-failure"])
async def test_a_waiting_notification_holds_back_only_its_own_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats(owners={"tg-main": "agent-one", "tg-other": "agent-one"})
    service.set_chat_delivery(chats)
    stopped = {"tg-main"}
    original_send = chats.send

    async def send(
        channel_id: str, message: str, platform_target: str, **kwargs: str | None
    ) -> None:
        if fault == "stopped-channel" and channel_id in stopped:
            raise ChannelError("Channel is stopped", possibly_delivered=False)
        await original_send(channel_id, message, platform_target, **kwargs)

    monkeypatch.setattr(chats, "send", send)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    scripted_runs(
        trigger,
        (RunStatus.COMPLETED, "First."),
        (RunStatus.COMPLETED, "Second."),
        (RunStatus.COMPLETED, "Elsewhere."),
    )
    for _ in range(2):
        await service._execution._trigger_job_run(service.get_job(job.id))
    other = CronDelivery(kind="chat", channel_id="tg-other", platform_target="chat-9")
    await service.update_job(job.id, delivery=other)
    await service._execution._trigger_job_run(service.get_job(job.id))

    if fault == "preparation-failure":
        masker = service._secret_masker()

        def mask(text: str) -> str:
            if "First." in text and stopped:
                raise OSError("masker unavailable")
            return masker.mask(text)

        monkeypatch.setattr(service, "_secret_masker", lambda: SimpleNamespace(mask=mask))
    await service._notifications.flush()

    # A failed preparation or a stopped chat holds back only its own messages.
    assert chats.sent == [("tg-other", "Elsewhere.", "chat-9", None)]
    assert service.get_job(job.id).delivery_progress()["waiting"] == 2
    stopped.clear()
    now = cron_timing._utc_now()
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: now + timedelta(seconds=60))
    await service._notifications.flush()
    assert [text for _, text, *_ in chats.sent] == ["Elsewhere.", "First.", "Second."]
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False], ids=["live", "at-startup"])
async def test_an_agent_rename_takes_the_waiting_notifications_along(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    # A finished job is history the rename leaves alone, but not its waiting message.
    history = await service.create_job(
        agent_id="agent-one",
        prompt="Report",
        schedule_type="interval",
        interval_seconds=60,
        remaining_runs=1,
        delivery=_CHAT,
    )
    scripted_runs(trigger, (RunStatus.COMPLETED, "The result."), (RunStatus.COMPLETED, "Done."))
    service.set_chat_delivery(None)
    assert (await service._execution._trigger_job_run(job)).succeeded
    assert (await service._execution._trigger_job_run(history)).succeeded
    assert service.get_job(history.id).status == "completed"
    # The rename moves the Channel first; until the messages follow, they wait.
    chats.owners["tg-main"] = "agent-two"
    service.set_chat_delivery(chats)
    await service._notifications.flush()
    assert chats.sent == []
    with monkeypatch.context() as interrupted:
        fail_cron_sync(interrupted, tmp_path)
        with pytest.raises(CronDurabilityError) as changed:
            if started:
                await service.retarget_agent_async(job.id, "agent-two")
            else:
                service.retarget_agent(job.id, "agent-two")
        assert changed.value.result == service.get_job(job.id)
        with pytest.raises(CronDurabilityError) as moved:
            if started:
                await service.retarget_notifications_async("agent-one", "agent-two")
            else:
                service.retarget_notifications("agent-one", "agent-two")
        assert moved.value.result == (history.id,)
    assert service.list_jobs() == make_service(tmp_path)[0].list_jobs()
    assert service.get_job(history.id).agent_id == "agent-one"
    now = cron_timing._utc_now()
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: now + timedelta(seconds=30))
    await service._notifications.flush()
    assert sorted(text for _, text, *_ in chats.sent) == ["Done.", "The result."]
    for job_id in (job.id, history.id):
        assert service.get_job(job_id).delivery_progress()["waiting"] == 0
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow_during_lookup", [False, True])
async def test_a_job_keeps_a_bounded_backlog_and_the_next_sent_message_counts_the_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overflow_during_lookup: bool
) -> None:
    monkeypatch.setattr(cron_notifications, "MAX_RETAINED_NOTIFICATIONS", 3)
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    long_answer = "word " * 2000
    scripted_runs(
        trigger,
        *[(RunStatus.COMPLETED, f"Answer {number}.") for number in (1, 2, 3)],
        (RunStatus.COMPLETED, long_answer),
    )
    service.set_chat_delivery(None)
    for _ in range(3):
        assert (await service._execution._trigger_job_run(job)).succeeded

    lookup_started, lookup_resume = asyncio.Event(), asyncio.Event()
    get_channel = chats.get_channel

    async def held_lookup(channel_id: str) -> SimpleNamespace:
        lookup_started.set()
        await lookup_resume.wait()
        return await get_channel(channel_id)

    flushing = None
    if overflow_during_lookup:
        monkeypatch.setattr(chats, "get_channel", held_lookup)
        service.set_chat_delivery(chats)
        flushing = asyncio.create_task(service._notifications.flush())
        await lookup_started.wait()
    assert (await service._execution._trigger_job_run(job)).succeeded

    stored = make_service(tmp_path)[0].get_job(job.id)
    assert stored.delivery_progress()["waiting"] == 3
    assert stored.dropped_notifications == 1
    # An answer longer than a chat message keeps is cut, and the cut says so.
    kept = stored.notifications[-1].text
    assert len(kept) <= CHAT_MESSAGE_MAX_CHARS < len(long_answer)
    assert kept.endswith("in vBot.]")

    if flushing is not None:
        lookup_resume.set()
        await flushing
    service.set_chat_delivery(chats)
    await service._notifications.flush()
    texts = [text for _, text, *_ in chats.sent]
    assert len(texts) == 3
    first_line, _, rest = texts[0].partition("\n\n")
    assert "1 earlier message" in first_line and rest == "Answer 2."
    assert texts[1:] == ["Answer 3.", kept]
    assert [json.loads(note.splitlines()[-1])["message"] for _, _, note, *_ in chats.notes] == texts
    assert service.get_job(job.id).dropped_notifications == 0
    await service.aclose()


@pytest.mark.asyncio
async def test_messages_for_a_deleted_channel_end_after_a_day_with_an_unread_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    alerts: list[CronFailureAlert] = []
    service.add_failure_alert_callback(alerts.append)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check",
        schedule_type="interval",
        interval_seconds=60,
        delivery=_CHAT,
    )
    scripted_runs(trigger, (RunStatus.COMPLETED, "The result."))
    del chats.owners["tg-main"]
    assert (await service._execution._trigger_job_run(job)).succeeded
    saves = 0
    save = service._save_jobs_async

    async def counted() -> None:
        nonlocal saves
        saves += 1
        await save()

    monkeypatch.setattr(service, "_save_jobs_async", counted)
    start = cron_timing._utc_now()
    clock = [start]
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: clock[0])

    await service._notifications.flush()
    assert saves == 1
    # Waiting on at the usual pace rewrites nothing.
    for minutes in (1, 2, 60):
        clock[0] = start + timedelta(minutes=minutes)
        await service._notifications.flush()
    assert saves == 1 and alerts == []
    assert service.get_job(job.id).delivery_progress()["waiting"] == 1

    clock[0] = start + timedelta(hours=24, minutes=1)
    await service._notifications.flush()
    gone = make_service(tmp_path)[0].get_job(job.id)
    assert gone.delivery_progress()["waiting"] == 0
    assert gone.unread_alert is not None and gone.unread_alert.kind == "delivery"
    assert "tg-main" in gone.unread_alert.message
    [alert] = alerts
    assert (alert.job_id, alert.message) == (job.id, gone.unread_alert.message)
    assert chats.sent == []
    await service.aclose()
