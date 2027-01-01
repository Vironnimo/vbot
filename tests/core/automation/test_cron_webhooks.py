"""Tests for jobs that run when their webhook receives an authenticated request."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import pytest

from core.automation import _cron_inbox as cron_inbox
from core.automation import _cron_timing as cron_timing
from core.automation import _cron_webhooks as cron_webhooks
from core.automation._cron_webhook_events import WEBHOOK_STATE_DIR_NAME, WebhookState, state_path
from core.automation.cron import (
    CronJobValidationError,
    CronService,
    CronStorageError,
    CronWatch,
)
from core.runs import RunStatus, WaitingWorkLimitError
from core.secrets import WEBHOOK_SECRETS
from core.utils.atomic import AtomicWriteSyncError, atomic_write_text
from tests.core.automation.cron_test_support import make_service, scripted_runs, secret_store

_TIMEOUT_SECONDS = 10.0


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    current = _Clock(datetime(2026, 10, 20, 12, 0, tzinfo=UTC))
    monkeypatch.setattr(cron_timing, "_utc_now", current)
    return current


async def _webhook_job(service: CronService, **fields: Any) -> tuple[str, str]:
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Summarize what happened",
        schedule_type="webhook",
        **fields,
    )
    return job.id, await service.webhook_secret(job.id)


async def _until(service: CronService, done: Any) -> None:
    """Wait until ``done()`` holds after a saved Cron change."""
    changed = asyncio.Event()
    unsubscribe = service.add_changed_callback(changed.set)
    try:
        while not done():
            changed.clear()
            await asyncio.wait_for(changed.wait(), timeout=_TIMEOUT_SECONDS)
    finally:
        unsubscribe()


def _bearer(secret: str, **headers: str) -> list[tuple[str, str]]:
    return [("authorization", f"Bearer {secret}"), *headers.items()]


def _signed(secret: str, body: bytes, **headers: str) -> list[tuple[str, str]]:
    digest = hmac.digest(secret.encode(), body, "sha256").hex()
    return [("x-hub-signature-256", f"sha256={digest}"), *headers.items()]


def _state(service: CronService, job_id: str) -> dict[str, Any]:
    path = state_path(service._cron_dir / WEBHOOK_STATE_DIR_NAME, job_id)
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _webhook_note(trigger_service: SimpleNamespace, call: int = -1) -> str:
    note = str(trigger_service.trigger_run.await_args_list[call].kwargs["context_note"])
    return note.split("\n\n")[0]


def _records(note: str) -> list[Any]:
    """The JSON records after the note's opening line, one per request."""
    decoder = json.JSONDecoder()
    text = note.split("\n", 1)[1]
    records, index = [], 0
    while index < len(text):
        record, index = decoder.raw_decode(text, index)
        records.append(record)
        index += 1
    return records


@pytest.mark.asyncio
async def test_a_request_with_the_secret_starts_a_run_with_its_payload_as_escaped_data(
    tmp_path: Path, clock: _Clock
) -> None:
    service, trigger_service = make_service(tmp_path, tz="Europe/Berlin")
    service.set_webhook_secrets(secret_store(tmp_path))
    service.bind_webhook_url("https://vbot.example.com", "internet")
    job_id, secret = await _webhook_job(service, remaining_runs=2)
    scripted_runs(trigger_service, (RunStatus.COMPLETED, "Noted."))
    job = service.get_job(job_id)
    assert (service.format_schedule(job), service.next_fire_at(job)) == ("webhook", None)
    status = service.webhook_status(job)
    assert status is not None
    assert status.url == f"https://vbot.example.com/api/hooks/{job_id}"
    assert service.project_occurrences(clock.now, clock.now + timedelta(days=7)).occurrences == []

    body = json.dumps({"action": "opened", "title": "<script>alert(1)</script>"}).encode()
    headers = _bearer(
        secret,
        **{
            "content-type": "application/json",
            "x-github-event": "pull_request",
            "x-github-delivery": "d-1",
            "x-hub-signature": "sha1=leaked",
            "cookie": "session=leaked",
        },
    )
    clock.now += timedelta(microseconds=123456)
    assert await service.receive_webhook(job_id, headers, body) == "accepted"
    # The request is stored before the sender hears that it was accepted.
    assert _state(service, job_id)["requests"][0]["body"]["action"] == "opened"

    await service.start()
    try:
        await _until(service, lambda: service.get_job(job_id).last_outcome == "success")
    finally:
        await service.aclose()

    note = _webhook_note(trigger_service)
    assert note.startswith("This run started because the job's webhook received a request.")
    assert "<script>" not in note and "secret" not in note.split("\n", 1)[1]
    assert _records(note) == [
        {
            "received_at": "2026-10-20T14:00:00.123456+02:00",
            "headers": {
                "content-type": "application/json",
                "x-github-delivery": "d-1",
                "x-github-event": "pull_request",
            },
            "body": {"action": "opened", "title": "<script>alert(1)</script>"},
        }
    ]
    finished = service.get_job(job_id)
    # A webhook job's repeat counts its Runs.
    assert (finished.remaining_runs, finished.status) == (1, "active")
    assert _state(service, job_id)["requests"] == []
    final = service.webhook_status(finished)
    assert final is not None
    assert (final.waiting, final.last_received_at) == (0, clock.now.isoformat())


@pytest.mark.asyncio
async def test_cancelling_a_request_during_its_save_keeps_it_waiting_for_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    saving, finish_save, changed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    service.add_changed_callback(changed.set)
    original_write = service._webhooks._write

    async def blocked_write(state: WebhookState) -> None:
        saving.set()
        await finish_save.wait()
        await original_write(state)

    monkeypatch.setattr(service._webhooks, "_write", blocked_write)
    request = asyncio.create_task(service.receive_webhook(job_id, _bearer(secret), b"first"))
    await saving.wait()
    request.cancel()
    finish_save.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    waiting = service.webhook_status(service.get_job(job_id))
    assert waiting is not None and waiting.waiting == 1
    assert changed.is_set() and service._webhooks.wake(job_id).is_set()
    assert [row["body"] for row in _state(service, job_id)["requests"]] == ["first"]

    assert await service.receive_webhook(job_id, _bearer(secret), b"second") == "accepted"
    assert [row["body"] for row in _state(service, job_id)["requests"]] == ["first", "second"]
    await service.aclose()


@pytest.mark.asyncio
async def test_webhook_retries_a_directory_sync_without_repeating_the_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    flushed: list[Path] = []

    def publish(path: Path, text: str) -> None:
        atomic_write_text(path, text)
        raise AtomicWriteSyncError("directory flush failed")

    try:
        with monkeypatch.context() as interrupted:
            interrupted.setattr(cron_inbox, "atomic_write_text", publish)
            interrupted.setattr(cron_inbox, "sync_directory", flushed.append)
            assert await service.receive_webhook(job_id, _bearer(secret), b"first") == "accepted"
        assert flushed == [service._cron_dir / WEBHOOK_STATE_DIR_NAME]
        assert await service.receive_webhook(job_id, _bearer(secret), b"second") == "accepted"
        assert [row["body"] for row in _state(service, job_id)["requests"]] == ["first", "second"]
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_refused_requests_are_alike_whatever_is_wrong(tmp_path: Path) -> None:
    service, _trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    paused_id, paused_secret = await _webhook_job(service, status="paused")
    timed = await service.create_job(
        agent_id="agent-one", prompt="Daily", schedule_type="cron", cron_expression="0 9 * * *"
    )
    body = b'{"ok": true}'
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    refused = [
        ("cron_unknown", _bearer(secret)),
        (job_id, _bearer("vbw_wrong")),
        (job_id, []),
        (job_id, [("authorization", f"Basic {secret}")]),
        (job_id, [*_bearer(secret), *_bearer(secret)]),
        (job_id, [("x-hub-signature-256", "sha256=" + "0" * 64)]),
        (paused_id, _bearer(paused_secret)),
        (timed.id, _bearer(secret)),
    ]
    for target, headers in refused:
        assert await service.receive_webhook(target, headers, body) == "refused", headers
    assert not (service._cron_dir / WEBHOOK_STATE_DIR_NAME).exists()

    # GitHub's signature over the raw body proves the secret too, in any case of its hex.
    for proof in (signature, signature.upper().replace("SHA256=", "sha256=")):
        assert (
            await service.receive_webhook(job_id, [("x-hub-signature-256", proof)], body)
            == "accepted"
        )
    assert len(_state(service, job_id)["requests"]) == 1

    # GitHub's ping for a new webhook is acknowledged once it proves the secret, but starts no Run.
    ping = _bearer(secret, **{"x-github-event": "ping"})
    assert await service.receive_webhook(job_id, ping, body) == "accepted"
    assert (
        await service.receive_webhook(
            job_id, _bearer("vbw_wrong", **{"x-github-event": "ping"}), body
        )
        == "refused"
    )
    assert len(_state(service, job_id)["requests"]) == 1


@pytest.mark.asyncio
async def test_signed_webhook_receipts_outlive_the_run_pause_and_restart(
    tmp_path: Path,
) -> None:
    service, trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    body = b'{"event": "sample"}'
    headers = _signed(secret, body, **{"x-github-delivery": "delivery-1"})
    results = await asyncio.gather(
        service.receive_webhook(job_id, headers, body),
        service.receive_webhook(job_id, _signed(secret, body), body),
    )
    assert results == ["accepted", "accepted"]
    assert len(_state(service, job_id)["requests"]) == 1
    scripted_runs(trigger, (RunStatus.COMPLETED, "Done."))
    await service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
    await service.update_job(job_id, status="paused")
    await service.aclose()

    restarted, _trigger = make_service(tmp_path)
    restarted.set_webhook_secrets(secret_store(tmp_path))
    await restarted.enable_job(job_id)
    assert await restarted.receive_webhook(job_id, headers, body) == "accepted"
    assert _state(restarted, job_id)["requests"] == []

    # Delivery IDs are unsigned metadata. A distinct authenticated body can
    # share the metadata, and a replay remains recognized after that admission.
    following = b'{"event": "following"}'
    assert (
        await restarted.receive_webhook(
            job_id, _signed(secret, following, **{"x-github-delivery": "delivery-1"}), following
        )
        == "accepted"
    )
    assert (
        await restarted.receive_webhook(
            job_id, _signed(secret, body, **{"x-github-delivery": "delivery-2"}), body
        )
        == "accepted"
    )
    assert [request["body"] for request in _state(restarted, job_id)["requests"]] == [
        {"event": "following"}
    ]
    # Bearer clients can send the same body for independent events.
    assert await restarted.receive_webhook(job_id, _bearer(secret), b"sample") == "accepted"
    assert await restarted.receive_webhook(job_id, _bearer(secret), b"sample") == "accepted"
    assert len(_state(restarted, job_id)["requests"]) == 3
    await restarted.aclose()


@pytest.mark.asyncio
async def test_signed_ping_acknowledgment_remembers_the_body_without_queuing(
    tmp_path: Path,
) -> None:
    service, _trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    ping = '{"zen": "sample", "hook_id": 1, "hook": {}}'
    for body in (ping.encode(), urlencode({"payload": ping}).encode()):
        assert await service.receive_webhook(job_id, _signed(secret, body), body) == "accepted"
    assert _state(service, job_id)["requests"] == []
    assert _state(service, job_id)["last_received_at"] is None

    event = b'{"action": "opened"}'
    headers = _signed(secret, event, **{"x-github-event": "ping"})
    assert await service.receive_webhook(job_id, headers, event) == "accepted"
    assert [item["body"] for item in _state(service, job_id)["requests"]] == [{"action": "opened"}]
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["ledger", "inbox", "blocked-directory", "blocked-marker"])
async def test_signed_receipt_handoff_survives_interrupted_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    service, trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    scripted_runs(trigger, (RunStatus.COMPLETED, "Done."))
    first, next_body = b"first accepted delivery", b"next delivery"
    assert await service.receive_webhook(job_id, _signed(secret, first), first) == "accepted"
    await service._execution._trigger_job_run(service.get_job(job_id), inbox=True)

    def unavailable(*_args: Any) -> None:
        raise OSError("temporary test storage failure")

    ledger = state_path(service._cron_dir / WEBHOOK_STATE_DIR_NAME, job_id).with_suffix(".receipts")
    marker = ledger / _state(service, job_id)["latest_receipt"]
    with monkeypatch.context() as interrupted:
        if step == "ledger":
            interrupted.setattr(cron_webhooks, "write_new_bytes", unavailable)
        elif step == "blocked-directory":
            ledger.write_bytes(b"")
        elif step == "blocked-marker":
            marker.mkdir(parents=True)
        else:
            interrupted.setattr(cron_inbox, "atomic_write_text", unavailable)
        assert (
            await service.receive_webhook(job_id, _signed(secret, next_body), next_body)
            == "unavailable"
        )
    if step == "blocked-directory":
        ledger.unlink()
    elif step == "blocked-marker":
        marker.rmdir()
    await service.aclose()

    restarted, _trigger = make_service(tmp_path)
    restarted.set_webhook_secrets(secret_store(tmp_path))
    await restarted.load_projection()
    assert await restarted.receive_webhook(job_id, _signed(secret, first), first) == "accepted"
    assert _state(restarted, job_id)["requests"] == []
    assert (
        await restarted.receive_webhook(job_id, _signed(secret, next_body), next_body) == "accepted"
    )
    assert await restarted.receive_webhook(job_id, _signed(secret, first), first) == "accepted"
    state = _state(restarted, job_id)
    assert [request["body"] for request in state["requests"]] == [next_body.decode()]
    assert state["latest_receipt"] != _signed(secret, next_body)[0][1].removeprefix("sha256=")
    await restarted.aclose()


@pytest.mark.asyncio
async def test_requests_during_a_run_start_one_follow_up_run_dropping_the_oldest_beyond_the_cap(
    tmp_path: Path, clock: _Clock
) -> None:
    service, trigger_service = make_service(tmp_path, tz="UTC")
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service, remaining_runs=2)
    admitted, finish = asyncio.Event(), asyncio.Event()

    async def trigger_run(*_args: Any, **_kwargs: Any) -> Any:
        async def wait() -> Any:
            admitted.set()
            await finish.wait()
            return SimpleNamespace(content="[SILENT]")

        return SimpleNamespace(id="run-1", session_id="ses-1", wait=wait)

    trigger_service.trigger_run.side_effect = trigger_run

    async def send(text: str) -> None:
        clock.now += timedelta(seconds=1)
        headers = _bearer(secret, **{"content-type": "text/plain"})
        assert await service.receive_webhook(job_id, headers, text.encode()) == "accepted"

    await send("first")
    run = asyncio.create_task(
        service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
    )
    await asyncio.wait_for(admitted.wait(), timeout=_TIMEOUT_SECONDS)
    # While the Run is active, requests wait; beyond the cap the oldest go first.
    for number in range(12):
        await send(f"update {number}")
    waiting = service.webhook_status(service.get_job(job_id))
    assert waiting is not None
    assert (waiting.waiting, waiting.dropped) == (10, 2)
    finish.set()
    await run

    finish.clear()
    admitted.clear()
    follow_up = asyncio.create_task(
        service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
    )
    await asyncio.wait_for(admitted.wait(), timeout=_TIMEOUT_SECONDS)
    note = _webhook_note(trigger_service)
    assert note.startswith(
        "This run started because the job's webhook received 10 requests. Each JSON record"
    )
    assert "2 earlier requests were dropped unseen" in note
    assert [record["body"] for record in _records(note)] == [
        f"update {number}" for number in range(2, 12)
    ]
    # The follow-up has spent the final Run, even before it returns an answer.
    assert service.get_job(job_id).remaining_runs == 0
    assert await service.receive_webhook(job_id, _bearer(secret), b"later") == "refused"
    finish.set()
    await follow_up
    assert trigger_service.trigger_run.await_count == 2
    after = service.webhook_status(service.get_job(job_id))
    assert after is not None and (after.waiting, after.dropped) == (0, 0)


@pytest.mark.asyncio
async def test_last_webhook_batch_defers_new_deliveries_until_admission_settles(
    tmp_path: Path,
) -> None:
    service, trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service, remaining_runs=1)
    responses: list[str] = []

    async def send(body: bytes) -> str:
        return await service.receive_webhook(job_id, _signed(secret, body), body)

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        responses.append(await send(b"first"))
        responses.append(await send(b"second"))
        raise WaitingWorkLimitError("Queue is full")

    try:
        assert await send(b"first") == "accepted"
        trigger.trigger_run.side_effect = refuse
        outcome = await service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
        assert not outcome.admitted
        assert responses == ["accepted", "unavailable"]
        assert [row["body"] for row in _state(service, job_id)["requests"]] == ["first"]
        # A retry can still join the final batch. No receipt was claimed for it.
        assert await send(b"second") == "accepted"
        scripted_runs(trigger, (RunStatus.COMPLETED, "Done."))
        await service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
        assert [row["body"] for row in _records(_webhook_note(trigger))] == ["first", "second"]
        assert service.get_job(job_id).status == "completed"
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read_failure",
    [None, "io", "warm-io", "corrupt", "invalid-timestamp", "duplicate-seq", "invalid-body"],
)
async def test_waiting_requests_survive_a_run_that_could_not_start_and_a_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read_failure: str | None,
) -> None:
    service, trigger_service = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    trigger_service.trigger_run.side_effect = RuntimeError("Queue is full")
    assert await service.receive_webhook(job_id, _bearer(secret), b"one") == "accepted"

    outcome = await service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
    assert outcome.admitted is False
    assert service.get_job(job_id).last_error == "Queue is full"

    if read_failure == "warm-io":
        restarted, restarted_trigger = service, trigger_service
        trigger_service.trigger_run.reset_mock(side_effect=True)
    else:
        restarted, restarted_trigger = make_service(tmp_path)
        restarted.set_webhook_secrets(secret_store(tmp_path))
    scripted_runs(restarted_trigger, (RunStatus.COMPLETED, "Done."))
    retry = asyncio.Event()

    async def wait_for_recovery(_delay: float) -> None:
        await retry.wait()

    monkeypatch.setattr(cron_timing, "_sleep", wait_for_recovery)
    path = state_path(service._cron_dir / WEBHOOK_STATE_DIR_NAME, job_id)
    saved = path.read_bytes()
    original_read = Path.read_text

    def read(target: Path, *args: Any, **kwargs: Any) -> str:
        if target == path:
            if read_failure in {"io", "warm-io"}:
                raise PermissionError("temporarily unavailable")
            if read_failure == "corrupt":
                return "not JSON"
            if read_failure == "invalid-timestamp":
                return json.dumps({**json.loads(saved), "last_received_at": "yesterday"})
            if read_failure == "duplicate-seq":
                payload = json.loads(saved)
                payload["requests"] *= 2
                return json.dumps(payload)
            if read_failure == "invalid-body":
                payload = json.loads(saved)
                payload["requests"][0]["body"] = "\udfff"
                return json.dumps(payload)
        return original_read(target, *args, **kwargs)

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, "read_text", read)
        await restarted.start()
        if read_failure:
            assert (
                await restarted.receive_webhook(job_id, _bearer(secret), b"not-accepted")
                == "unavailable"
            )
            status = restarted.webhook_status(restarted.get_job(job_id))
            assert status is not None and status.error
            assert path.read_bytes() == saved
    retry.set()
    try:
        await _until(restarted, lambda: restarted.get_job(job_id).last_outcome == "success")
        # The secret outlives the process, so the sender keeps working.
        assert await restarted.receive_webhook(job_id, _bearer(secret), b"two") == "accepted"
        status = restarted.webhook_status(restarted.get_job(job_id))
        assert status is not None and not status.error
    finally:
        await restarted.aclose()
    first = _records(_webhook_note(restarted_trigger, 0))
    assert [record["body"] for record in first] == ["one"]


@pytest.mark.asyncio
async def test_waiting_cap_applies_again_when_a_batch_returns_to_the_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger = make_service(tmp_path, tz="UTC")
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    auth = _bearer(secret, **{"content-type": "text/plain"})
    taken, refuse, backoff = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def reject_admission(*_args: Any, **_kwargs: Any) -> None:
        taken.set()
        await refuse.wait()
        raise WaitingWorkLimitError("Queue is full")

    async def wait_for_retry(_delay: float) -> None:
        backoff.set()
        await asyncio.Future()

    trigger.trigger_run.side_effect = reject_admission
    monkeypatch.setattr(cron_timing, "_sleep", wait_for_retry)
    assert await service.receive_webhook(job_id, auth, b"oldest") == "accepted"
    await service.start()
    try:
        await asyncio.wait_for(taken.wait(), timeout=_TIMEOUT_SECONDS)
        for number in range(10):
            assert await service.receive_webhook(job_id, auth, str(number).encode()) == "accepted"
        status = service.webhook_status(service.get_job(job_id))
        assert status is not None and (status.waiting, status.dropped) == (10, 0)
        path = state_path(service._cron_dir / WEBHOOK_STATE_DIR_NAME, job_id)
        interrupted_state = path.read_bytes()
        refuse.set()
        await asyncio.wait_for(backoff.wait(), timeout=_TIMEOUT_SECONDS)
        status = service.webhook_status(service.get_job(job_id))
        assert status is not None and (status.waiting, status.dropped) == (10, 1)
        saved = _state(service, job_id)
        assert saved["dropped"] == 1
        assert [item["body"] for item in saved["requests"]] == list(map(str, range(10)))
    finally:
        await service.aclose()

    # Restart from a snapshot made while the first batch was still awaiting admission.
    path.write_bytes(interrupted_state)
    restarted, restarted_trigger = make_service(tmp_path, tz="UTC")
    scripted_runs(restarted_trigger, (RunStatus.COMPLETED, "[SILENT]"))
    await restarted.start()
    try:
        status = restarted.webhook_status(restarted.get_job(job_id))
        assert status is not None and (status.waiting, status.dropped) == (10, 1)
        await _until(restarted, lambda: restarted.get_job(job_id).last_outcome == "success")
        records = _records(_webhook_note(restarted_trigger))
        assert [item["body"] for item in records] == list(map(str, range(10)))
    finally:
        await restarted.aclose()


@pytest.mark.asyncio
async def test_webhook_text_keeps_its_charset_through_admission_and_restart(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)

    async def deliver(content_type: str, body: bytes) -> str:
        headers = _signed(secret, body, **{"content-type": content_type})
        return await service.receive_webhook(job_id, headers, body)

    euro = b"Preis 50 \x80"
    assert await service.receive_webhook(job_id, [], euro) == "refused"
    for media_type, invalid in [
        ("text/plain", euro),
        ("text/plain; charset=us-ascii", euro),
        ("text/plain; charset=unicode_escape", b"literal"),
        ("text/plain; charset=latin1; charset=utf-8", b"ambiguous"),
        ("text/plain; charset=utf-8", b"a" * 16_000 + b"\xc3"),
        ("text/plain; charset=utf-8-sig", b"\xef\xbb"),
        ("text/plain; charset=utf-16", b"A\0"),
        ("application/x-www-form-urlencoded", b"value=%FF"),
    ]:
        assert await deliver(media_type, invalid) == "invalid_encoding"

    # A corrected header can admit the same signed bytes. After acceptance
    # another header change still refers to the same delivery.
    windows = 'text/plain; Charset="Windows-1252"'
    assert await deliver(windows, euro) == "accepted"
    assert await deliver("text/plain", euro) == "accepted"
    assert await deliver(windows, b"Preis 50 \xa3") == "accepted"
    latin = "text/plain; name=" + "x" * 200 + "; charset=ISO-8859-1"
    assert await deliver(latin, b"K\xf6ln") == "accepted"
    assert await deliver(latin, b"K\xfcln") == "accepted"
    assert await deliver(latin, b"Code \xc2\xa3") == "accepted"
    assert await deliver("text/plain; charset=utf-8", "€".encode()) == "accepted"
    assert await deliver("application/json; charset=latin1", '"£"'.encode()) == "accepted"
    expected = ["Preis 50 €", "Preis 50 £", "Köln", "Küln", "Code Â£", "€", "£"]
    assert [r["body"] for r in _state(service, job_id)["requests"]] == expected
    await service.aclose()

    restarted, trigger = make_service(tmp_path)
    scripted_runs(trigger, (RunStatus.COMPLETED, "[SILENT]"))
    await restarted._execution._trigger_job_run(restarted.get_job(job_id), inbox=True)
    assert [r["body"] for r in _records(_webhook_note(trigger))] == expected
    await restarted.aclose()


@pytest.mark.asyncio
async def test_bodies_reach_the_run_rendered_and_cut(tmp_path: Path) -> None:
    service, _ = make_service(tmp_path, tz="UTC")
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    form = "application/x-www-form-urlencoded"
    for content_type, body in [
        (form, b"payload=%7B%22zen%22%3A%22Keep+it+logically+awesome.%22%7D"),
        (form, b"payload=ready"),
        (form, b"payload=%22ready%22"),
        (form, b"payload="),
        (form, b"payload=null"),
        ("application/json", b"null"),
        ("application/json", b""),
    ]:
        headers = _bearer(secret, **{"content-type": content_type})
        assert await service.receive_webhook(job_id, headers, body) == "accepted"
    await service.aclose()

    service, trigger_service = make_service(tmp_path, tz="UTC")
    service.set_webhook_secrets(secret_store(tmp_path))
    scripted_runs(trigger_service, *[(RunStatus.COMPLETED, "[SILENT]")] * 8)
    await service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
    records = _records(_webhook_note(trigger_service))
    assert [record["body"] for record in records[:-1]] == [
        {"zen": "Keep it logically awesome."},
        {"payload": "ready"},
        "ready",
        {"payload": ""},
        None,
        None,
    ]
    assert "body" not in records[-1]

    async def run_with(content_type: str, body: bytes) -> list[Any]:
        headers = _bearer(secret, **{"content-type": content_type})
        assert await service.receive_webhook(job_id, headers, body) == "accepted"
        await service._execution._trigger_job_run(service.get_job(job_id), inbox=True)
        return _records(_webhook_note(trigger_service))

    assert (await run_with("text/plain", b"line one\nline two"))[0]["body"] == (
        "line one\nline two"
    )
    literal = b"[" + b"0," * 3400 + b'"END"]\n'
    assert (await run_with("text/plain", literal))[0]["body"] == literal.decode()
    assert (await run_with("application/example+json", b"[1,2]"))[0]["body"] == [1, 2]
    for invalid_json in (b'{"count":NaN}', b'{"count":1e999}', b'{"label":"\\ud800"}'):
        assert (await run_with("application/json", invalid_json))[0][
            "body"
        ] == invalid_json.decode()
    long_body = json.dumps({"items": [{"n": number} for number in range(2000)]}).encode()
    record = (await run_with("application/json", long_body))[0]
    note = _webhook_note(trigger_service)
    assert "is cut after 16000 characters" in note
    assert isinstance(record["body"], str) and len(record["body"]) <= 16000
    assert record["body"].startswith('{\n  "items": [')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage,ping", [("proof", False), ("proof", True), ("state", False), ("state-error", False)]
)
async def test_rotation_refuses_old_proofs_still_waiting_for_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, ping: bool
) -> None:
    service, _trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    checked, finish_check, issued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    worker_run = cron_webhooks._WEBHOOK_WORKERS.run
    read_state = service._webhooks._state
    issue_secret = service._webhooks.issue_secret

    async def mark_issued(target: str) -> str:
        rotated = await issue_secret(target)
        issued.set()
        return rotated

    async def delayed_check(function: Any, *args: Any, **kwargs: Any) -> Any:
        result = await worker_run(function, *args, **kwargs)
        if stage == "proof" and function is cron_webhooks._events.accept_request:
            checked.set()
            await finish_check.wait()
        return result

    async def delayed_state(target: str) -> WebhookState:
        result = await read_state(target)
        if stage in {"state", "state-error"} and not finish_check.is_set():
            checked.set()
            await finish_check.wait()
            if stage == "state-error":
                raise CronStorageError("temporarily unavailable")
        return result

    monkeypatch.setattr(cron_webhooks._WEBHOOK_WORKERS, "run", delayed_check)
    monkeypatch.setattr(service._webhooks, "_state", delayed_state)
    monkeypatch.setattr(service._webhooks, "issue_secret", mark_issued)
    headers = _bearer(secret, **({"x-github-event": "ping"} if ping else {}))
    receiving = asyncio.create_task(service.receive_webhook(job_id, headers, b"payload"))
    try:
        await checked.wait()
        rotation = asyncio.create_task(service.rotate_webhook_secret(job_id))
        await issued.wait()
        finish_check.set()
        await rotation
        assert await receiving == "refused"
        status = service.webhook_status(service.get_job(job_id))
        assert status is not None and status.waiting == 0
    finally:
        finish_check.set()
        await asyncio.gather(receiving, return_exceptions=True)
        await service.aclose()


@pytest.mark.asyncio
async def test_webhook_retries_remain_bounded_through_a_long_storage_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger = make_service(tmp_path)
    service.set_webhook_secrets(secret_store(tmp_path))
    job_id, secret = await _webhook_job(service)
    assert await service.receive_webhook(job_id, _bearer(secret), b"waiting") == "accepted"
    scripted_runs(trigger, (RunStatus.COMPLETED, "Done."))
    waiting = service._webhooks.waiting
    delays: list[float] = []

    async def unavailable(target: str) -> int:
        if len(delays) < 1100:
            raise CronStorageError("temporarily unavailable")
        return await waiting(target)

    async def record_delay(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(service._webhooks, "waiting", unavailable)
    monkeypatch.setattr(cron_timing, "_sleep", record_delay)
    await service.start()
    try:
        await _until(service, lambda: service.get_job(job_id).last_outcome == "success")
        assert trigger.trigger_run.await_count == 1
        assert len(delays) == 1100
        assert delays[:3] == [60, 120, 240]
        assert delays[-1] == max(delays) == 3600
        assert _records(_webhook_note(trigger))[0]["body"] == "waiting"
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_reactivation_cannot_reuse_waiting_requests_from_a_discarded_webhook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _trigger = make_service(tmp_path)
    store = secret_store(tmp_path)
    service.set_webhook_secrets(store)
    try:
        job_id, secret = await _webhook_job(service)
        assert await service.receive_webhook(job_id, _bearer(secret), b"old") == "accepted"
        path = state_path(service._cron_dir / WEBHOOK_STATE_DIR_NAME, job_id)
        original_unlink = Path.unlink

        def deny_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
            if self == path:
                raise PermissionError("temporarily unavailable")
            original_unlink(self, *args, **kwargs)

        with monkeypatch.context() as denied:
            denied.setattr(Path, "unlink", deny_unlink)
            await service.update_job(job_id, schedule_type="cron", cron_expression="0 9 * * *")
            assert path.is_file()
            with pytest.raises(CronStorageError):
                await service.update_job(job_id, schedule_type="webhook", cron_expression=None)
            assert service.get_job(job_id).schedule_type == "cron"
            assert store.entry(WEBHOOK_SECRETS, job_id) is None

        await service.update_job(job_id, schedule_type="webhook", cron_expression=None)
        renewed = await service.webhook_secret(job_id)
        assert renewed != secret
        assert await service.receive_webhook(job_id, _bearer(renewed), b"new") == "accepted"
        assert [item["body"] for item in _state(service, job_id)["requests"]] == ["new"]
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["prepare", "save"])
async def test_webhook_activation_settles_secret_with_the_job_on_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    service, _trigger = make_service(tmp_path)
    store = secret_store(tmp_path)
    service.set_webhook_secrets(store)
    try:
        job = await service.create_job(
            agent_id="agent-one",
            prompt="Record arrivals",
            schedule_type="cron",
            cron_expression="0 9 * * *",
        )
        reached, proceed = asyncio.Event(), asyncio.Event()
        if phase == "prepare":
            issue = service._webhooks.issue_secret

            async def issue_then_wait(job_id: str) -> str:
                secret = await issue(job_id)
                reached.set()
                await proceed.wait()
                return secret

            monkeypatch.setattr(service._webhooks, "issue_secret", issue_then_wait)
        else:
            save = service._save_jobs_async

            async def wait_then_save() -> None:
                reached.set()
                await proceed.wait()
                await save()

            monkeypatch.setattr(service, "_save_jobs_async", wait_then_save)
        activation = asyncio.create_task(
            service.update_job(job.id, schedule_type="webhook", cron_expression=None)
        )
        await reached.wait()
        activation.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await activation

        if phase == "prepare":
            assert service.get_job(job.id).schedule_type == "cron"
            assert store.entry(WEBHOOK_SECRETS, job.id) is None
        else:
            assert service.get_job(job.id).schedule_type == "webhook"
            secret = await service.webhook_secret(job.id)
            assert secret == store.entry(WEBHOOK_SECRETS, job.id)
            assert await service.receive_webhook(job.id, _bearer(secret), b"new") == "accepted"
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("flush_failed", [False, True])
async def test_rotation_retires_the_old_secret_even_during_a_cache_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flush_failed: bool
) -> None:
    store = secret_store(tmp_path)
    service, _trigger = make_service(tmp_path)
    service.set_webhook_secrets(store)
    job_id, secret = await _webhook_job(service)

    # A cache-miss read that started before rotation must not restore the old secret.
    service.set_webhook_secrets(store)
    read_started, finish_read = asyncio.Event(), asyncio.Event()
    worker_run = cron_webhooks._WEBHOOK_WORKERS.run

    async def delayed_read(function: Any, *args: Any, **kwargs: Any) -> Any:
        result = await worker_run(function, *args, **kwargs)
        if function == store.entry and not read_started.is_set():
            read_started.set()
            await finish_read.wait()
        return result

    def fail_sync(*_args: Any) -> None:
        raise OSError("directory unavailable")

    with monkeypatch.context() as delayed:
        delayed.setattr(cron_webhooks._WEBHOOK_WORKERS, "run", delayed_read)
        reading = asyncio.create_task(service.webhook_secret(job_id))
        await read_started.wait()
        try:
            # A second read populated the cache before the first could return.
            assert await service.webhook_secret(job_id) == secret
            if flush_failed:
                delayed.setattr("core.utils.atomic._fsync_replace_directories", fail_sync)
                with pytest.raises(CronStorageError):
                    await service.rotate_webhook_secret(job_id, actor="rpc")
                rotated = store.entry(WEBHOOK_SECRETS, job_id)
            else:
                rotated = await service.rotate_webhook_secret(job_id, actor="rpc")
        finally:
            finish_read.set()
        assert await reading == rotated
    assert await service.webhook_secret(job_id) == rotated
    assert rotated and rotated != secret
    assert await service.receive_webhook(job_id, _bearer(secret), b"x") == "refused"
    assert await service.receive_webhook(job_id, _bearer(rotated), b"x") == "accepted"


@pytest.mark.asyncio
async def test_the_secret_lives_in_the_secret_store_and_follows_the_job(tmp_path: Path) -> None:
    store = secret_store(tmp_path)
    service, _trigger = make_service(tmp_path)

    # Without a Secret Store no job can get a webhook, and a webhook takes no watch.
    with pytest.raises(CronJobValidationError, match="webhook is unavailable"):
        await _webhook_job(service)
    service.set_webhook_secrets(store)
    with pytest.raises(CronJobValidationError, match="not to a one-time, event, webhook or email"):
        await _webhook_job(service, watch=CronWatch.parse("url", "https://example.com"))

    job_id, secret = await _webhook_job(service)
    assert secret.startswith("vbw_") and len(secret) > 40
    assert store.entry(WEBHOOK_SECRETS, job_id) == secret
    jobs_text = (service._cron_dir / "jobs.json").read_text(encoding="utf-8")
    assert secret not in jobs_text and '"schedule_type": "webhook"' in jobs_text
    body = b"sample event"
    assert await service.receive_webhook(job_id, _signed(secret, body), body) == "accepted"
    more = b"second event"
    assert await service.receive_webhook(job_id, _signed(secret, more), more) == "accepted"
    inbox_path = state_path(service._cron_dir / WEBHOOK_STATE_DIR_NAME, job_id)
    receipts = inbox_path.with_suffix(".receipts")
    assert receipts.is_dir()
    rotated = await service.rotate_webhook_secret(job_id, actor="rpc")
    assert not receipts.exists()
    assert "latest_receipt" not in _state(service, job_id)
    assert await service.receive_webhook(job_id, _signed(secret, body), body) == "refused"
    assert await service.receive_webhook(job_id, _signed(rotated, body), body) == "accepted"
    assert await service.receive_webhook(job_id, _signed(rotated, more), more) == "accepted"
    assert await service.receive_webhook(job_id, _bearer(secret), b"x") == "refused"
    assert await service.receive_webhook(job_id, _bearer(rotated), b"x") == "accepted"
    assert len(_state(service, job_id)["requests"]) == 5
    assert receipts.is_dir()

    # Leaving the webhook schedule drops the secret and the waiting requests.
    await service.update_job(job_id, schedule_type="cron", cron_expression="0 9 * * *")
    assert store.entry(WEBHOOK_SECRETS, job_id) is None
    assert not inbox_path.exists()
    assert not receipts.exists()
    assert service.webhook_status(service.get_job(job_id)) is None
    with pytest.raises(CronJobValidationError, match="has no webhook"):
        await service.webhook_secret(job_id)

    # Coming back gets a new secret; deleting the job removes it.
    await service.update_job(job_id, schedule_type="webhook", cron_expression=None)
    renewed = await service.webhook_secret(job_id)
    assert renewed not in {secret, rotated}
    await service.delete_job(job_id)
    assert store.entry(WEBHOOK_SECRETS, job_id) is None

    # A job whose secret went missing refuses requests until it is rotated.
    other_id, other_secret = await _webhook_job(service)
    store.remove_entry(WEBHOOK_SECRETS, other_id)
    reopened, _ = make_service(tmp_path)
    reopened.set_webhook_secrets(secret_store(tmp_path))
    await reopened.start()
    try:
        assert await reopened.receive_webhook(other_id, _bearer(other_secret), b"x") == "refused"
        with pytest.raises(CronStorageError, match="rotate it"):
            await reopened.webhook_secret(other_id)
        fresh = await reopened.rotate_webhook_secret(other_id)
        assert await reopened.receive_webhook(other_id, _bearer(fresh), b"x") == "accepted"
    finally:
        await reopened.aclose()


@pytest.mark.asyncio
async def test_switching_a_program_job_to_webhook_preserves_only_the_new_secret_after_reload(
    tmp_path: Path,
) -> None:
    store = secret_store(tmp_path)
    service, _ = make_service(tmp_path)
    service.set_webhook_secrets(store)
    try:
        job = await service.create_job(agent_id="agent-one", schedule_type="task", actor="rpc")
        task_secret = await service.webhook_secret(job.id)
        assert store.entry(WEBHOOK_SECRETS, job.id) == task_secret
        await service.update_job(job.id, schedule_type="webhook", prompt="Report", actor="rpc")
        webhook_secret = await service.webhook_secret(job.id)
        assert webhook_secret != task_secret
        assert store.entry(WEBHOOK_SECRETS, job.id) is None
    finally:
        await service.aclose()

    reopened, _ = make_service(tmp_path)
    reopened.set_webhook_secrets(secret_store(tmp_path))
    try:
        assert reopened.get_job(job.id).schedule_type == "webhook"
        assert await reopened.webhook_secret(job.id) == webhook_secret
    finally:
        await reopened.aclose()
