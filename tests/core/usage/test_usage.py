"""Durable Model accounting and upgrade import behavior."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from core.chat.messages import ChatMessage
from core.database import (
    DatabaseError,
    DatabaseUnavailableError,
    create_data_snapshot,
    restore_data_snapshot,
    write_bootstrap_marker,
)
from core.model_tasks.image import ImageExecutionError
from core.models.pricing import TokenPricing, TokenRates, price_usage
from core.providers.errors import NetworkError, ProviderRateLimitError, ProviderUsageLimitError
from core.sessions import ChatSessionManager
from core.usage import (
    MAX_REQUEST_TOKENS,
    CacheProbe,
    UsagePage,
    UsageRecorder,
    set_request_token_sum,
)
from core.utils.errors import ProviderError
from tests.core.sessions.history_fixtures import seed_history
from tests.core.usage.usage_test_support import read_ledger


@pytest.fixture
def recorder(tmp_path: Path):
    write_bootstrap_marker(tmp_path)
    owner = UsageRecorder(
        tmp_path / "model-usage.db",
        pricing_lookup=lambda _: TokenPricing("fixture", TokenRates(input=2, output=4)),
    )
    yield owner
    owner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("damaged", "unreadable"),
    [
        # A retained JSON number can be valid for SQLite yet exceed Python's digit limit.
        pytest.param("history", '{"extra":' + "1" * 5000 + "}", id="integer-limit"),
        pytest.param("history", r'{"usage_call_id":"\ud800"}', id="invalid-call-id"),
        pytest.param("ledger", "[]", id="not-an-object"),
        pytest.param("ledger", '{"extra":1e500}', id="nonfinite-extension"),
        pytest.param("ledger", r'{"extra":"\ud800"}', id="invalid-text-extension"),
        pytest.param("ledger", '{"request_token_parts":1}', id="invalid-parts"),
    ],
)
async def test_unreadable_historical_usage_keeps_evidence_and_admits_other_calls(
    recorder, damaged, unreadable
):
    sessions = ChatSessionManager(recorder.database.path.parent, maintain_search=False)
    try:
        session = sessions.create("agent")
        original = await recorder.start(model="p/m", kind="chat")
        await recorder.finish(original, {"input_tokens": 3})
        seed_history(
            session,
            [
                ChatMessage.assistant(
                    model="p/m",
                    content="answer",
                    usage={"usage_call_id": original, "input_tokens": 3},
                )
            ],
        )
        if damaged == "history":
            table, field = "assistant_entries", "usage_extra_json"
            database = sessions.database
        else:
            table, field = "usage_calls", "usage_json"
            database = recorder.database
        with database.read() as connection:
            intact = connection.execute(f"SELECT {field} FROM {table}").fetchone()[0]
        database.write(
            lambda connection: connection.execute(f"UPDATE {table} SET {field}=?", (unreadable,))
        )
        with pytest.raises(DatabaseError):
            recorder.prepare_session_history(sessions, strict=True)
        recorder.prepare_session_history(sessions, strict=False)
        with pytest.raises(DatabaseUnavailableError):
            sessions.delete(session.address)
        with database.read() as connection:
            assert connection.execute(f"SELECT {field} FROM {table}").fetchone()[0] == unreadable
        independent = await recorder.start(model="p/other", kind="chat")
        await recorder.finish(independent, {"input_tokens": 7})
        database.write(
            lambda connection: connection.execute(
                f"UPDATE {table} SET {field}=? WHERE {field}=?", (intact, unreadable)
            )
        )
        recorder.import_session_history(sessions)
        sessions.delete(session.address)
        assert {record.id: record.usage["input_tokens"] for record in read_ledger(recorder)[1]} == {
            original: 3,
            independent: 7,
        }
    finally:
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_field", ["reported_cost_usd", "cost"])
@pytest.mark.parametrize("next_field", ["reported_cost_usd", "cost"])
async def test_cumulative_updates_retain_one_call_and_field_provenance(
    recorder, first_field, next_field
):
    identifier = await recorder.start(model="p/model::p:api", kind="live_voice")
    provider_cost = {"amount_usd": 0.1, "source": "provider"}
    if first_field == "cost":
        provider_cost.update({"billing_source": "go", "list_cost_usd": 0.11, "allowance_usd": 0.03})
    first = await recorder.update(
        identifier,
        {
            "input_tokens": 12,
            first_field: 0.1 if first_field == "reported_cost_usd" else provider_cost,
        },
    )
    revision, records = read_ledger(recorder)
    assert first["usage_call_id"] == identifier
    assert "output_tokens" not in records[0].usage
    assert records[0].usage["cost"] == provider_cost
    estimate = {
        "reported_cost_usd": 0.3,
        "cost": {"amount_usd": 0.3, "source": "provider", "estimated": True},
    }
    assert (await recorder.update(identifier, estimate))["cost"] == provider_cost
    enriched = await recorder.update(identifier, {"input_tokens": 20, "output_tokens": 3})
    assert enriched["cost"] == provider_cost
    enriched = await recorder.update(
        identifier, {"cost": {"amount_usd": 0.0001, "source": "catalog"}}
    )
    assert enriched["cost"] == provider_cost
    if first_field == "cost":
        partial = {key: value for key, value in provider_cost.items() if key != "allowance_usd"}
        partial["list_cost_usd"] = 0.12
        enriched = await recorder.finish(identifier, {"cost": partial})
        assert enriched["cost"] == {**partial, "allowance_usd": 0.03}
        new_payer = {"amount_usd": 0.1, "source": "provider", "billing_source": "balance"}
        enriched = await recorder.update(identifier, {"cost": new_payer})
        assert enriched["cost"] == new_payer
    updated_cost = {"amount_usd": 0.2, "source": "provider"}
    await recorder.update(
        identifier,
        {next_field: 0.2 if next_field == "reported_cost_usd" else updated_cost},
    )
    await recorder.finish(identifier)
    newer, changed = read_ledger(recorder, revision)
    assert newer > revision
    assert len(changed) == 1
    assert changed[0].model == "p/model"
    assert changed[0].status == "completed"
    assert changed[0].usage["input_tokens"] == 20
    assert changed[0].usage["output_tokens"] == 3
    assert changed[0].usage["cost"] == updated_cost
    assert read_ledger(recorder, newer) == (newer, ())

    estimated_first = await recorder.start(model="p/model", kind="live_voice")
    assert (await recorder.update(estimated_first, estimate))["cost"] == estimate["cost"]
    local = {"cost": {"amount_usd": 0.0001, "source": "catalog"}}
    assert (await recorder.update(estimated_first, local))["cost"] == estimate["cost"]
    # An actual charge for the same amount supersedes an explicitly marked estimate.
    amount = estimate["reported_cost_usd"]
    actual = {"amount_usd": amount, "source": "provider"}
    upgraded = await recorder.finish(
        estimated_first,
        {next_field: amount if next_field == "reported_cost_usd" else actual},
    )
    assert upgraded["cost"] == actual


@pytest.mark.asyncio
async def test_execution_totals_use_settled_owner_usage_and_historical_prices(recorder):
    async def start(owner="factory", group="card", run="step"):
        return await recorder.start(
            model="p/model", kind="chat", owner_name=owner, group_id=group, run_id=run
        )

    first = await start()
    estimate = {"source": "provider", "amount_usd": 0.3, "estimated": True}
    charged = await recorder.finish(
        first,
        {"input_tokens": 10, "output_tokens": 2, "reported_cost_usd": 0.1, "cost": estimate},
    )
    assert charged["cost"] == {"source": "provider", "amount_usd": 0.1}
    await recorder.update(first, {"cost": estimate})
    second = await start(run="rework")
    await recorder.finish(
        second, {"input_tokens": 20, "output_tokens": 3, "reported_cost_usd": 0.2}
    )
    await start()  # Still running: absence of final counters is not missing settled usage.
    for owner, group in (("another", "card"), ("factory", "other")):
        await recorder.finish(await start(owner, group), {"input_tokens": 999, "output_tokens": 1})
    total = await recorder.execution_totals("factory", "card")
    assert total == {
        "calls": 2,
        "input_tokens": 30,
        "output_tokens": 5,
        "unreported_calls": 0,
        "unpriced_calls": 0,
        "cost_usd": 0.3,
    }
    step = await recorder.execution_totals("factory", "card", ["step"])
    assert step["calls"] == 1 and step["cost_usd"] == 0.1
    assert (await recorder.execution_totals("factory", "card", []))["calls"] == 0
    # Failed/cancelled work remains chargeable; missing data stays explicitly unknown.
    await recorder.finish(await start(), {}, status="cancelled")
    total = await recorder.execution_totals("factory", "card")
    assert total["unreported_calls"] == total["unpriced_calls"] == 1
    assert total["cost_usd"] == 0.3
    pages = []
    cursor = 0
    ledger = None
    while True:
        page = await recorder.execution_changes("factory", cursor, ledger_id=ledger, limit=1)
        ledger, cursor = page["ledger_id"], page["revision"]
        pages.extend(page["groups"])
        if not page["more"]:
            break
    assert {item["group_id"] for item in pages} == {"card", "other"}
    await recorder.update(first, {"input_tokens": 12, "reported_cost_usd": 0.05})
    changed = await recorder.execution_changes("factory", cursor, ledger_id=ledger)
    assert len(changed["groups"]) == 1
    assert changed["groups"][0]["group_id"] == "card"
    assert changed["groups"][0]["usage"]["cost_nano_usd"] == 250_000_000
    assert changed["groups"][0]["usage"]["input_tokens"] == 32
    assert (
        await recorder.execution_changes(
            "factory",
            changed["revision"],
            ledger_id=ledger,
        )
    )["groups"] == []
    reset = await recorder.execution_changes("factory", changed["revision"], ledger_id="restored")
    assert {item["group_id"] for item in reset["groups"]} == {"card", "other"}


@pytest.mark.asyncio
async def test_changes_stream_in_pages_whose_last_watermark_covers_concurrent_changes(recorder):
    first, second, third = [await recorder.start(model="p/m", kind="decision") for _ in range(3)]
    pages = recorder.read_since(page_size=2)
    assert [record.id for record in next(pages).records] == [first, second]
    # One delivered and one not yet delivered call change between two pages.
    await recorder.finish(first, {"input_tokens": 1})
    await recorder.finish(third, {"input_tokens": 3})
    rest = list(pages)
    assert [(record.id, record.status) for page in rest for record in page.records] == [
        (first, "completed"),
        (third, "completed"),
    ]
    latest = rest[-1].revision
    assert latest == read_ledger(recorder)[0]
    # Nothing changed after the watermark: exactly one empty page arrives.
    assert list(recorder.read_since(latest)) == [UsagePage(latest, ())]


@pytest.mark.asyncio
async def test_unknown_attempts_and_estimate_enrichment_are_not_zero_usage(recorder):
    failed = await recorder.start(model="p/m", kind="image_generation")
    unknown = await recorder.finish(failed, status="failed")
    assert "input_tokens" not in unknown
    assert unknown["cost"]["amount_usd"] is None
    chat = await recorder.start(model="p/m", kind="chat")
    await recorder.finish(chat, {"input_tokens": 5})
    recorder.database.write(
        lambda connection: connection.execute(
            "UPDATE usage_calls SET usage_json=json_set(usage_json, "
            "'$.cost.pricing.rates.future', 8) WHERE id=?",
            (chat,),
        )
    )
    enriched = await recorder.update(
        chat, {"input_tokens": 5, "output_tokens": 4, "output_tokens_estimated": True}
    )
    assert enriched["estimated"] is True
    assert enriched["cost"]["estimated_tokens"] is True
    assert enriched["cost"]["amount_usd"] == pytest.approx(0.000026)
    assert enriched["cost"]["pricing"]["rates"]["future"] == 8
    assert (
        await recorder.update(
            chat,
            {"input_tokens_estimated": True, "output_tokens": -1, "output_tokens_estimated": False},
        )
        == enriched
    )
    measured = await recorder.update(chat, {"output_tokens": 2})
    assert "estimated" not in measured
    assert "output_tokens_estimated" not in measured
    assert len(read_ledger(recorder)[1]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unpriced",
    [None, "after-reasoning", "before-output", "prevalued-partial"],
    ids=["priced", "temporarily-unpriced", "first-report-partial", "prevalued-partial"],
)
async def test_token_enrichment_keeps_snapshot_pricing_after_catalog_refresh(tmp_path, unpriced):
    write_bootstrap_marker(tmp_path)
    pricing = TokenPricing("original", TokenRates(input=2, output=4))
    owner = UsageRecorder(tmp_path / "model-usage.db", pricing_lookup=lambda _: pricing)
    try:
        identifier = await owner.start(model="p/m", kind="chat")
        usage = {"input_tokens": 12}
        if unpriced == "prevalued-partial":
            usage["cost"] = price_usage(usage, pricing)
        elif unpriced != "before-output":
            usage["output_tokens"] = 3
        original = await owner.finish(identifier, usage)
        assert original["cost"]["pricing"] == pricing.to_dict()
        pricing = TokenPricing("refreshed", TokenRates(input=20, output=40))
        if unpriced == "after-reasoning":
            pending = await owner.update(identifier, {"reasoning_tokens": 4})
            assert pending["cost"]["amount_usd"] is None
            assert pending["cost"]["reason"] == "invalid_reasoning"
            assert read_ledger(owner)[1][0].usage["cost"]["pricing"] == original["cost"]["pricing"]

        enriched = await owner.update(identifier, {"output_tokens": 4})

        assert enriched["cost"]["pricing"] == original["cost"]["pricing"]
        assert enriched["cost"]["amount_usd"] == pytest.approx(0.00004)
        later = await owner.start(model="p/m", kind="chat")
        current = await owner.finish(later, {"input_tokens": 12, "output_tokens": 4})
        assert current["cost"]["pricing"] == pricing.to_dict()
        assert current["cost"]["amount_usd"] == pytest.approx(0.0004)
    finally:
        owner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("text_size", [20, 8192], ids=["bounded", "large"])
async def test_accounting_returns_but_never_stores_producer_usage_metadata(recorder, text_size):
    identifier = await recorder.start(model="p/m", kind="chat")
    usage = {
        "input_tokens": 10,
        "output_tokens": 2,
        "context_usage": {"tokens": 8, "estimated": False},
        "producer_extension": {"text": "x" * text_size},
    }
    returned = await recorder.finish(identifier, usage)
    assert returned["context_usage"] == usage["context_usage"]
    assert returned["producer_extension"] == usage["producer_extension"]
    stored = read_ledger(recorder)[1][0].usage
    assert "context_usage" not in stored
    assert "producer_extension" not in stored


@pytest.mark.asyncio
async def test_request_counter_limit_preserves_valid_siblings_billing_and_proven_sums(recorder):
    limit = MAX_REQUEST_TOKENS
    first = await recorder.start(model="p/m", kind="chat", owner_name="factory", group_id="g")
    bill = {"source": "provider", "amount_usd": 0.25, "billing_source": "go"}
    usage = {
        "input_tokens": limit + 1,
        "output_tokens": limit,
        "cache_read_tokens": 7,
        "reasoning_tokens": limit + 1,
        "input_tokens_estimated": True,
        "estimated": True,
        "speed": {
            "tokens": limit + 1,
            "first_token_ms": 10,
            "window_ms": limit + 50,
            "output_tokens_per_second": 8,
        },
        "cost": bill,
        "request_token_parts": {"input_tokens": [limit, 2]},
    }
    saved = await recorder.finish(first, usage)
    assert saved == {
        "usage_call_id": first,
        "output_tokens": limit,
        "cache_read_tokens": 7,
        "cost": bill,
        "speed": {"first_token_ms": 10, "window_ms": limit + 50},
    }
    second = await recorder.start(model="p/m", kind="chat", owner_name="factory", group_id="g")
    measurements = {"output_tokens": 10}
    set_request_token_sum(measurements, "input_tokens", [limit, 100])
    await recorder.finish(second, measurements)
    await recorder.update(second, {"output_tokens": 11})
    totals = await recorder.execution_totals("factory", "g")
    assert (totals["input_tokens"], totals["output_tokens"], totals["unreported_calls"]) == (
        limit + 100,
        limit + 11,
        1,
    )
    saved = await recorder.update(second, {"input_tokens": 12})
    assert "request_token_parts" not in saved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before_groups", [True, False], ids=["first-group-backfill", "existing-groups"]
)
async def test_open_repairs_only_outliers_and_republishes_group_totals(
    tmp_path, monkeypatch, before_groups
):
    from core.usage import _execution_totals, _repair
    from core.usage import usage as owner

    write_bootstrap_marker(tmp_path)
    spec = owner.usage_database_spec

    def earlier(path):
        original = spec(path)
        schema = original.schema_sql.replace(_repair.OUTLIER_INDEX_SQL, "")
        if before_groups:
            schema = schema.removesuffix(_execution_totals.SCHEMA_SQL)
        return replace(
            original,
            schema_sql=schema,
            after_open=None,
            migrations=() if before_groups else original.migrations,
        )

    path = tmp_path / "model-usage.db"
    monkeypatch.setattr(owner, "usage_database_spec", earlier)
    ledger = UsageRecorder(path)
    try:
        scope = {"owner_name": "o", "group_id": "g", "run_id": "r"}
        valid = await ledger.start(model="p/m", kind="chat", **scope)
        await ledger.finish(valid, {"output_tokens": 7, "reported_cost_usd": 0.2})
        originals = []
        for _ in range(2 if before_groups else 1):
            call = await ledger.start(model="p/m", kind="chat", **scope)
            originals.append(call)
            raw = json.dumps(
                {
                    "input_tokens": 2**63 - 1,
                    "output_tokens": 3,
                    "future": [4],
                    "cost": {
                        "source": "catalog",
                        "amount_usd": 100.0,
                        "pricing": {"source": "test", "rates": {"input": 1, "output": 1}},
                    },
                }
            )
            ledger.database.write(
                lambda conn, call=call, raw=raw: conn.execute(
                    "UPDATE usage_calls SET usage_json=?, status='completed' WHERE id=?",
                    (raw, call),
                )
            )
        watermark = read_ledger(ledger)[0]
        ledger.close()
        monkeypatch.setattr(owner, "usage_database_spec", spec)
        ledger = UsageRecorder(path)
        revision, rows = read_ledger(ledger, watermark)
        assert {row.id for row in rows} == set(originals)
        for row in rows:
            assert "input_tokens" not in row.usage
            assert row.usage["output_tokens"] == 3 and row.usage["future"] == [4]
            assert row.usage["cost"]["amount_usd"] is None
            assert row.usage["cost"]["pricing"]["rates"]["input"] == 1
        totals = await ledger.execution_totals("o", "g")
        assert totals == await ledger.execution_totals("o", "g", ["r"])
        assert totals["input_tokens"] == 0 and totals["output_tokens"] == 7 + 3 * len(rows)
        assert totals["cost_usd"] == 0.2 and totals["unpriced_calls"] == len(rows)
        assert (await ledger.execution_changes("o"))["groups"][0]["usage"][
            "cost_nano_usd"
        ] == 200_000_000
        ledger.close()
        ledger = UsageRecorder(path)
        assert read_ledger(ledger, revision) == (revision, ())
        await ledger.update(originals[0], {"input_tokens": 1})
        assert (await ledger.execution_totals("o", "g"))["input_tokens"] == 1
    finally:
        ledger.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True], ids=["first-write", "retried-write"])
async def test_settlement_records_duration_and_only_a_failure_keeps_its_class(
    tmp_path, monkeypatch, retry
):
    write_bootstrap_marker(tmp_path)
    now = [100.0]
    owner = UsageRecorder(tmp_path / "model-usage.db", clock=lambda: now[0])
    try:
        failed = await owner.start(model="p/m", kind="chat")
        cancelled = await owner.start(model="p/m", kind="chat")
        completed = await owner.start(model="p/m", kind="chat")
        now[0] += 2.5
        await owner.update(failed, {"input_tokens": 3})
        now[0] += 0.25
        error = ProviderError("Provider error: 529", retryable=True)
        error.status_code = 529
        await owner.finish(failed, status="failed", failure=error)
        await owner.finish(cancelled, status="cancelled", failure=error)
        owner.capture_duration_ms(completed)
        now[0] += 10  # Local response preparation takes time after the Provider has finished.
        if retry:
            write = owner.database.write

            def failed_write(operation, **options):
                def fail(connection):
                    operation(connection)
                    raise DatabaseUnavailableError("test settlement rollback")

                return write(fail, **options)

            with monkeypatch.context() as blocked:
                blocked.setattr(owner.database, "write", failed_write)
                with pytest.raises(DatabaseUnavailableError):
                    await owner.finish(completed, failure=error)
            now[0] += 60
        await owner.finish(completed, failure=error)
        now[0] += 60
        # A repeated settlement keeps the first duration.
        await owner.finish(completed)
        outcomes = {
            record.id: (record.duration_ms, record.failure_class, record.http_status)
            for record in read_ledger(owner)[1]
        }
        assert outcomes == {
            failed: (2750, "server", 529),
            cancelled: (2750, None, None),
            completed: (2750, None, None),
        }
    finally:
        owner.close()


def _wrapped(error: BaseException, wrapper: BaseException) -> BaseException:
    try:
        raise wrapper from error
    except BaseException as raised:
        return raised


def _status_error(status: int) -> ProviderError:
    error = ProviderError(f"Provider error: {status}", retryable=False)
    error.status_code = status
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (ProviderRateLimitError("Rate limited"), ("rate_limit", None)),
        (ProviderUsageLimitError("Quota exhausted"), ("usage_limit", None)),
        (_status_error(404), ("rejected", 404)),
        (_status_error(504), ("timeout", 504)),
        # A wrapper without a class of its own defers to its cause and its status.
        (_wrapped(_status_error(503), ImageExecutionError("failed")), ("server", 503)),
        (_wrapped(NetworkError("reset"), ImageExecutionError("failed")), ("network", None)),
        # An in-band Provider error has neither a subclass nor a status.
        (ProviderError("overloaded", retryable=True), ("provider", None)),
        (ValueError("bug"), ("internal", None)),
        ("incomplete", ("incomplete", None)),
    ],
)
async def test_a_failure_is_kept_as_its_class_and_http_status(recorder, failure, expected):
    identifier = await recorder.start(model="p/m", kind="image_generation")
    await recorder.finish(identifier, status="failed", failure=failure)
    record = read_ledger(recorder)[1][0]
    assert (record.failure_class, record.http_status) == expected


@pytest.mark.asyncio
async def test_restart_marks_unfinished_call_interrupted_and_snapshots_cover_it(recorder):
    identifier = await recorder.start(model="p/m", kind="music_generation")
    path = recorder.database.path
    snapshot = create_data_snapshot(path.parent, reason="test", databases=(recorder.database,))
    assert snapshot is not None
    recorder.close()
    reopened = UsageRecorder(path)
    try:
        record = read_ledger(reopened)[1][0]
        assert record.id == identifier
        assert record.status == "interrupted"
        assert record.usage == {}
        assert (record.duration_ms, record.failure_class, record.http_status) == (None,) * 3
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["start", "finish"])
async def test_cancelled_writes_settle_before_repeated_cancellation(recorder, monkeypatch, step):
    """A started call never stays started, and reported Usage is never lost, on cancel."""
    identifier = await recorder.start(model="p/m", kind="chat") if step == "finish" else None
    entered, release = threading.Event(), threading.Event()
    original = recorder.database.write

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(recorder.database, "write", delayed)
    pending = asyncio.create_task(
        recorder.finish(identifier, {"input_tokens": 8})
        if identifier is not None
        else recorder.start(model="p/m", kind="chat")
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    [record] = read_ledger(recorder)[1]
    if step == "finish":
        assert record.usage["input_tokens"] == 8
    else:
        assert record.status == "cancelled"


@pytest.mark.asyncio
async def test_history_import_deduplicates_calls_and_retains_archive_and_fork_spend(recorder):
    sessions = ChatSessionManager(recorder.database.path.parent, maintain_search=False)
    try:
        origin = sessions.create("agent")
        old = ChatMessage.assistant(model="p/m", content="private", usage={"input_tokens": 10})
        seed_history(origin, [old])
        fork = await sessions.fork(origin.address, target_agent_id="agent")
        call_id = await recorder.start(
            model="p/m", kind="chat", agent_id="agent", session_id=fork.id
        )
        usage = await recorder.finish(call_id, {"input_tokens": 7, "output_tokens": 2})
        seed_history(
            fork,
            [
                ChatMessage.assistant(model="p/m", content="secret", usage=usage),
                ChatMessage.assistant(model="p/m", content="caption"),
                replace(ChatMessage.assistant(model="p/m", content="partial"), interrupted=True),
            ],
        )
        await sessions.archive(origin.address)
        recorder.import_session_history(sessions)
        revision, records = read_ledger(recorder)
        assert len(records) == 2
        assert (
            next(record for record in records if record.id == call_id).session_generation_id
            == sessions.list_history_versions([fork.address])[fork.address][0]
        )
        assert sum(record.usage.get("input_tokens", 0) for record in records) == 17
        recorder.import_session_history(sessions)
        assert read_ledger(recorder, revision) == (revision, ())
        sessions.delete(fork.address)
        recorder.import_session_history(sessions)
        assert len(read_ledger(recorder)[1]) == 2
        assert "private" not in str(records) and "secret" not in str(records)
    finally:
        sessions.close()


def test_a_restart_keeps_the_ledger_id_and_resumes_the_import_from_its_cursor(
    recorder, monkeypatch
):
    root = recorder.database.path.parent
    sessions = ChatSessionManager(root, maintain_search=False)
    try:
        session = sessions.create("agent")
        seed_history(
            session,
            [
                ChatMessage.assistant(model="p/m", content="a", usage={"input_tokens": 2})
                for _ in range(2)
            ],
        )
        recorder.import_session_history(sessions)
        cursor = sessions.usage_history()[-1]["entry_key"]
    finally:
        sessions.close()
    path, ledger_id = recorder.database.path, recorder.ledger_id
    recorder.close()
    reopened, sessions = UsageRecorder(path), ChatSessionManager(root, maintain_search=False)
    try:
        assert reopened.ledger_id == ledger_id
        reads: list[int] = []
        history = sessions.usage_history

        def recorded(after_entry_key: int = 0, *, limit: int = 1000):
            reads.append(after_entry_key)
            if len(reads) == 1:
                raise DatabaseUnavailableError("busy")
            return history(after_entry_key, limit=limit)

        monkeypatch.setattr(sessions, "usage_history", recorded)
        reopened.prepare_session_history(sessions, strict=False)
        with pytest.raises(DatabaseUnavailableError):
            sessions.delete(session.address)
        reopened.import_session_history(sessions)
        sessions.delete(session.address)
        assert reads == [cursor, cursor]
    finally:
        reopened.close()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sample", ["charged", "estimated", "timed-chat", "provider-window"])
@pytest.mark.usefixtures("current_format_data_directory")
async def test_upgrading_revisits_history_for_provider_estimates_or_chat_speed(
    tmp_path, monkeypatch, sample
):
    from core.usage import usage as owner

    estimated = sample == "estimated"
    timed = sample == "timed-chat"
    native = sample == "provider-window"

    spec = owner.usage_database_spec
    monkeypatch.setattr(
        owner,
        "usage_database_spec",
        lambda path: replace(
            spec(path),
            migrations=tuple(
                m
                for m in spec(path).migrations
                if m.name
                not in {
                    "history_provider_charges",
                    "history_effective_output",
                    "history_run_owners",
                }
            ),
        ),
    )
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    path = tmp_path / "model-usage.db"
    recorder = UsageRecorder(path)
    try:
        session = sessions.create("agent")
        identifier = await recorder.start(model="p/m", kind="chat")
        cost = {"source": "provider", "amount_usd": 0.5}
        if estimated:
            cost["estimated"] = True
        measurements: dict[str, object] = {"output_tokens": 50} if timed else {}
        if native:
            measurements["speed"] = {"basis": "provider", "tokens": 100, "window_ms": 500}
        await recorder.finish(identifier, {"cost": cost, "reported_cost_usd": 0.5, **measurements})
        if timed:
            recorder.database.write(
                lambda connection: connection.execute(
                    "UPDATE usage_calls SET duration_ms=2000 WHERE id=?", (identifier,)
                )
            )
        actual = {"source": "provider", "amount_usd": 0.7}
        seed_history(
            session,
            [
                ChatMessage.assistant(
                    model="p/m",
                    content="ok",
                    usage={"usage_call_id": identifier, "cost": actual, **measurements},
                )
            ],
        )
        cursor = sessions.usage_history()[-1]["entry_key"]
        recorder.database.write(
            lambda connection: connection.execute(
                "INSERT INTO usage_imports(name,source_id,cursor) VALUES (?,?,?)",
                (
                    "session-history-v3" if timed or native else "session-history-v2",
                    sessions.database.database_id,
                    cursor,
                ),
            )
        )
        recorder.close()
        monkeypatch.setattr(owner, "usage_database_spec", spec)
        recorder = UsageRecorder(path)
        history = sessions.usage_history
        reads = []

        def recorded(after_entry_key=0, *, limit=1000):
            reads.append(after_entry_key)
            return history(after_entry_key, limit=limit)

        monkeypatch.setattr(sessions, "usage_history", recorded)
        recorder.import_session_history(sessions)
        assert reads == ([0, cursor] if estimated or timed or native else [cursor])
        [record] = read_ledger(recorder)[1]
        assert record.usage.get("historical_request_output_tokens") == (50 if timed else None)
        assert record.usage["cost"] == (actual if estimated else cost)
        assert record.usage.get("reported_cost_usd") == (None if estimated else 0.5)
    finally:
        recorder.close()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot_status", "interrupted", "unknown_charge"),
    [
        ("started", False, False),
        ("started", True, False),
        ("completed", False, False),
        ("completed", False, True),
    ],
)
async def test_usage_restore_recovers_existing_call_from_newer_session(
    recorder, snapshot_status, interrupted, unknown_charge
):
    root = recorder.database.path.parent
    sessions = ChatSessionManager(root, maintain_search=False)
    recovered = None
    try:
        session = sessions.create("agent")
        identifier = await recorder.start(
            model="p/m", kind="chat", agent_id="agent", session_id=session.id
        )
        if snapshot_status == "completed":
            await recorder.finish(
                identifier,
                {"input_tokens": 17, "output_tokens": 3}
                if unknown_charge
                else {"input_tokens": 17, "output_tokens": 8, "output_tokens_estimated": True},
            )
        snapshot = create_data_snapshot(
            root, reason="test", databases=(recorder.database, sessions.database)
        )
        assert snapshot is not None
        final_usage = {"input_tokens": 17, "output_tokens": 3}
        if unknown_charge:
            # A newer gateway bill can establish that the balance charge is unknown.
            final_usage["cost"] = {
                "source": "unknown",
                "amount_usd": None,
                "billing_source": "byok",
                "list_cost_usd": 0.008,
            }
        usage = await recorder.finish(
            identifier,
            final_usage,
            status="cancelled" if interrupted else "completed",
        )
        seed_history(
            session,
            [
                ChatMessage.assistant(
                    model="p/m", content="answer", usage=usage, interrupted=interrupted
                )
            ],
        )
        path = recorder.database.path
        ledger_id = recorder.ledger_id
        recorder.close()
        restore_data_snapshot(root, snapshot, names=("model_usage",))
        recovered = UsageRecorder(path)
        # Projections of the restored ledger rebuild instead of continuing.
        assert recovered.ledger_id != ledger_id
        recovered.import_session_history(sessions)
        revision, records = read_ledger(recovered)
        assert len(records) == 1
        record = records[0]
        assert record.id == identifier
        assert record.status == ("interrupted" if interrupted else "completed")
        expected = dict(usage)
        if interrupted:
            expected["historical_response_incomplete"] = True
        if record.status == "completed" and record.duration_ms:
            expected["historical_request_output_tokens"] = 3
            expected["historical_request_message_id"] = sessions.usage_history()[0]["message_id"]
        assert record.usage == expected
        assert record.agent_id == "agent" and record.session_id == session.id
        recovered.import_session_history(sessions)
        assert read_ledger(recovered, revision) == (revision, ())
    finally:
        if recovered is not None:
            recovered.close()
        sessions.close()


SPEED = {
    "first_token_ms": 900,
    "duration_ms": 4100,
    "output_tokens_per_second": 62.5,
    "tokens": 200,
    "window_ms": 3200,
    "basis": "output",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "provider_field"),
    [
        # A copied receipt cannot settle a different Run. Only the original
        # can recover a pending request or an interruption after restart.
        ("started", "reported_cost_usd"),
        ("interrupted", "cost"),
        ("failed", "reported_cost_usd"),
        ("cancelled", "cost"),
    ],
)
async def test_history_import_retains_stronger_measurements_cost_and_outcome(
    recorder, status, provider_field
):
    sessions = ChatSessionManager(recorder.database.path.parent, maintain_search=False)
    try:
        provider_cost = {"amount_usd": 0.7, "source": "provider"}
        archive_cost = {"reported_cost_usd": 0.1}
        expected_cost = provider_cost
        if provider_field == "cost":
            provider_cost.update({"billing_source": "go", "list_cost_usd": 0.9})
            archive_cost = {"cost": {**provider_cost, "list_cost_usd": 1, "allowance_usd": 0.03}}
            expected_cost = {**provider_cost, "allowance_usd": 0.03}
        original = sessions.create("original").start_run("original-run")
        identifier = await recorder.start(
            model="p/original",
            kind="chat",
            agent_id="original",
            session_id=original.id,
            run_id=original.run_id,
        )
        initial = {
            "input_tokens": 11,
            provider_field: 0.7 if provider_field == "reported_cost_usd" else provider_cost,
        }
        if status == "started":
            await recorder.update(identifier, initial)
        else:
            await recorder.finish(identifier, initial, status=status)
        recorder.database.write(
            lambda connection: connection.execute(
                "UPDATE usage_calls SET usage_json=json_set(usage_json, "
                "'$.cost.future', 9) WHERE id=?",
                (identifier,),
            )
        )
        seed_history(
            sessions.create("agent"),
            [
                ChatMessage.assistant(
                    model="p/original",
                    content="answer",
                    usage={
                        "usage_call_id": identifier,
                        "input_tokens": 3,
                        "estimated": True,
                        "input_tokens_estimated": True,
                        "output_tokens": 4,
                        "output_tokens_estimated": True,
                        "cache_read_tokens": 1,
                        **archive_cost,
                        "speed": SPEED,
                    },
                )
            ],
        )
        # A different Session can reuse the original Run id. A conflicting
        # Model still disqualifies its receipt when the ledger lacks a generation.
        sessions.create("other").start_run("original-run").append(
            ChatMessage.assistant(
                model="p/other", content="copy", usage={"usage_call_id": identifier}
            )
        )
        recorder.import_session_history(sessions)
        record = read_ledger(recorder)[1][0]
        assert record.status == status
        assert record.usage["input_tokens"] == 11
        assert "input_tokens_estimated" not in record.usage
        assert record.usage["output_tokens"] == 4
        assert record.usage["output_tokens_estimated"] is True
        assert record.usage["cache_read_tokens"] == 1
        assert record.usage["speed"] == SPEED
        assert record.usage["cost"] == {**expected_cost, "future": 9}
        if provider_field == "reported_cost_usd":
            assert record.usage["reported_cost_usd"] == 0.7
        assert record.model == "p/original"
        assert record.agent_id == "original" and record.session_id == original.id
        # A copied receipt may fill missing counters but cannot tie the call
        # to a different Run before the original receipt is imported.
        assert record.session_generation_id is None and record.chat_origin is None
        original.append(
            ChatMessage.assistant(
                model="p/original::route", content="answer", usage={"usage_call_id": identifier}
            )
        )
        recorder.import_session_history(sessions)
        [record] = read_ledger(recorder)[1]
        assert record.session_generation_id == original.generation_id
        assert record.chat_origin == "user"
        assert record.status == ("completed" if status in {"started", "interrupted"} else status)
    finally:
        sessions.close()


@pytest.mark.parametrize("new_message_count", [0, 1, 2], ids=["empty", "rewound", "caught-up"])
def test_session_restore_replays_reused_entry_keys_and_resets_empty_cursor(
    recorder, new_message_count
):
    root = recorder.database.path.parent
    sessions = ChatSessionManager(root, maintain_search=False)
    try:
        session = sessions.create("agent")
        address = session.address
        snapshot = create_data_snapshot(
            root, reason="test", databases=(recorder.database, sessions.database)
        )
        assert snapshot is not None
        seed_history(
            session,
            [
                ChatMessage.assistant(model=f"p/old-{n}", content="a", usage={"input_tokens": 2})
                for n in range(2)
            ],
        )
        old_keys = [record["entry_key"] for record in sessions.usage_history()]
        recorder.import_session_history(sessions)
        sessions.close()
        restore_data_snapshot(root, snapshot, names=("sessions",))
        sessions = ChatSessionManager(root, maintain_search=False)
        restored = sessions.get(address)
        assert restored is not None
        seed_history(
            restored,
            [
                ChatMessage.assistant(model=f"p/new-{n}", content="b", usage={"input_tokens": 3})
                for n in range(new_message_count)
            ],
        )
        assert [record["entry_key"] for record in sessions.usage_history()] == old_keys[
            :new_message_count
        ]
        recorder.import_session_history(sessions)
        if new_message_count == 0:
            seed_history(
                restored,
                [ChatMessage.assistant(model="p/new-0", content="b", usage={"input_tokens": 3})],
            )
            recorder.import_session_history(sessions)
        revision, records = read_ledger(recorder)
        expected_new = max(1, new_message_count)
        assert len(records) == 2 + expected_new
        assert {record.model for record in records} == {
            "p/old-0",
            "p/old-1",
            *(f"p/new-{n}" for n in range(expected_new)),
        }
        assert sum(record.usage["input_tokens"] for record in records) == 4 + 3 * expected_new
        recorder.import_session_history(sessions)
        assert read_ledger(recorder, revision) == (revision, ())
    finally:
        sessions.close()


def test_legacy_import_counts_compaction_and_distinct_entries_with_same_message_id(recorder):
    sessions = ChatSessionManager(recorder.database.path.parent, maintain_search=False)
    try:
        session = sessions.create("agent")
        answer = ChatMessage.assistant(model="p/m", content="a", usage={"input_tokens": 3})
        checkpoint = ChatMessage.compaction_checkpoint(
            summary="summary",
            projection=[],
            compacted_token_count=2,
            context_tokens_before=4,
            context_tokens_after=2,
            strategy="summary_tail",
        )
        checkpoint = replace(
            checkpoint,
            usage={
                **checkpoint.usage,
                "model_call": {
                    "model": "p/summary",
                    "usage": {"input_tokens": 4, "output_tokens": 1},
                },
            },
        )
        unattributed = replace(
            checkpoint,
            usage={
                **checkpoint.usage,
                "model_call": {"model": {"id": 4}, "usage": {"input_tokens": 2}},
            },
        )
        seed_history(session, [answer, replace(answer, content="b"), checkpoint, unattributed])
        recorder.import_session_history(sessions)
        records = read_ledger(recorder)[1]
        assert [record.kind for record in records] == ["chat", "chat", "compaction", "compaction"]
        assert records[2].model == "p/summary"
        assert records[2].usage["output_tokens"] == 1
        assert records[3].model == "unknown"
        assert records[3].usage["input_tokens"] == 2
    finally:
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_call", [False, True], ids=["record", "call_update"])
async def test_input_estimate_calibration_learns_per_model_and_survives_restart(
    recorder: UsageRecorder, with_call: bool
):
    model = "anthropic/claude::anthropic:api"

    async def learn(measured: int, estimated: int, **flags: bool) -> str | None:
        if not with_call:
            recorder.record_input_estimate(model, measured=measured, estimated=estimated)
            return None
        # A call's measured input teaches the calibration with its Usage update.
        call = await recorder.start(model=model, kind="chat")
        await recorder.update(
            call, {"input_tokens": measured, **flags}, input_estimate=(model, estimated)
        )
        return call

    assert recorder.input_estimate_factor(model) == 1.0
    # Tiny requests and implausible ratios are not evidence.
    await learn(900, 600)
    await learn(500_000, 100_000)
    if with_call:
        # Nor is an estimated input.
        estimated_call = await learn(125_000, 100_000, input_tokens_estimated=True)
        assert estimated_call is not None
        settled = await recorder.finish(
            estimated_call,
            {"input_tokens": None, "input_tokens_estimated": False, "output_tokens": 2},
            input_estimate=(model, 100_000),
        )
        assert settled["input_tokens_estimated"] and settled["output_tokens"] == 2
    assert recorder.input_estimate_factor(model) == 1.0
    last_call = None
    for _ in range(40):
        last_call = await learn(125_000, 100_000)
    learned = recorder.input_estimate_factor(model)
    assert 1.2 < learned < 1.25
    # The Connection scope is not part of the calibrated identity; other Models are unaffected.
    assert recorder.input_estimate_factor("anthropic/claude::anthropic:other") == learned
    assert recorder.input_estimate_factor("openai/gpt") == 1.0
    path = recorder.database.path
    recorder.close()
    reopened = UsageRecorder(path)
    try:
        assert reopened.input_estimate_factor(model) == learned
        if with_call:
            assert last_call is not None
            await reopened.update(
                last_call, {"input_tokens": 125_000}, input_estimate=(model, 100_000)
            )
            assert reopened.input_estimate_factor(model) == learned
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_prompt_cache_retention_learns_from_cache_probes_and_survives_restart(
    recorder: UsageRecorder,
):
    async def probe(pause: float, cache_read: int | None, *, status: str = "completed") -> None:
        call = await recorder.start(model="p/m", kind="chat")
        usage = {"input_tokens": 60_000}
        if cache_read is not None:
            usage["cache_read_tokens"] = cache_read
        await recorder.finish(
            call,
            usage,
            status=status,
            failure=RuntimeError("lost") if status == "failed" else None,
            cache_probe=CacheProbe("p", pause, 50_000),
        )

    for _ in range(4):
        # Neither a failed call, a Provider without cache reports nor a tiny
        # prefix is evidence.
        await probe(3_000, 0, status="failed")
        await probe(3_000, None)
    tiny = await recorder.start(model="p/m", kind="chat")
    await recorder.finish(tiny, {"cache_read_tokens": 0}, cache_probe=CacheProbe("p", 3_000, 900))
    assert recorder.prompt_cache_retention_seconds("p") is None
    # Three observations fall just below the evidence threshold. Repeating
    # the last settlement must not count as a fourth, even across a restart.
    cold = CacheProbe("other", 400, 50_000)
    for _ in range(2):
        call = await recorder.start(model="other/m", kind="chat")
        await recorder.finish(call, {"cache_read_tokens": 0}, cache_probe=cold)
    repeated = await recorder.start(model="other/m", kind="chat")
    await recorder.finish(repeated, {"cache_read_tokens": 0})
    await recorder.finish(repeated, cache_probe=cold)
    for _ in range(4):
        await probe(400, 49_000)
        await probe(1_500, 10_000)
        await probe(2_500, 0)
    # The cache survives five minutes and is gone from twenty on.
    assert recorder.prompt_cache_retention_seconds("p") == 1_200
    assert recorder.prompt_cache_retention_seconds("other") is None
    for _ in range(8):
        await probe(1_500, 49_000)
    # A bucket that hits again moves the learned retention past it.
    assert recorder.prompt_cache_retention_seconds("p") == 2_400
    path = recorder.database.path
    recorder.close()
    reopened = UsageRecorder(path)
    try:
        assert reopened.prompt_cache_retention_seconds("p") == 2_400
        await reopened.finish(repeated, cache_probe=cold)
        assert reopened.prompt_cache_retention_seconds("other") is None
        fourth = await reopened.start(model="other/m", kind="chat")
        await reopened.finish(fourth, {"cache_read_tokens": 0}, cache_probe=cold)
        assert reopened.prompt_cache_retention_seconds("other") == 300
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("weight", ["1" + "0" * 500, "1e500"], ids=["oversized", "infinite"])
async def test_unusable_prompt_cache_weights_are_relearned(recorder, weight):
    async def probe(owner: UsageRecorder) -> None:
        call = await owner.start(model="p/m", kind="chat")
        await owner.finish(call, {"cache_read_tokens": 0}, cache_probe=CacheProbe("p", 400, 50_000))

    await probe(recorder)
    path = recorder.database.path
    recorder.database.write(
        lambda connection: connection.execute(
            "UPDATE prompt_cache_retention SET buckets_json="
            "json_set(buckets_json, '$.probes[0]', json(?))",
            (weight,),
        )
    )
    recorder.close()
    reopened = UsageRecorder(path)
    try:
        assert reopened.prompt_cache_retention_seconds("p") is None
        for _ in range(4):
            await probe(reopened)
        assert reopened.prompt_cache_retention_seconds("p") == 300
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("final", [{"input_tokens": 125_000}, {}, {"output_tokens": 2}])
async def test_retry_usage_calibrates_from_only_the_final_attempt(recorder, final):
    model = "openai/retry-calibration"
    call = await recorder.start(model=model, kind="chat")
    usage = {
        "input_tokens": 200_000,
        "output_tokens": 10,
        "last_request_usage": final,
        "context_usage": {"tokens": 1},
    }
    finished = await recorder.finish(call, usage)
    assert finished["last_request_usage"] == final
    assert finished["context_usage"] == {"tokens": 1}
    updated = await recorder.update(call, finished, input_estimate=(model, 100_000))
    assert updated["input_tokens"] == 200_000
    assert updated["last_request_usage"] == final
    assert (recorder.input_estimate_factor(model) > 1.0) is ("input_tokens" in final)
    learned = recorder.input_estimate_factor(model)
    await recorder.finish(call, finished, input_estimate=(model, 100_000))
    assert recorder.input_estimate_factor(model) == learned
    [record] = read_ledger(recorder)[1]
    assert record.usage["input_tokens"] == 200_000
    assert "last_request_usage" not in record.usage


@pytest.mark.asyncio
async def test_a_known_session_generation_is_recorded_without_a_session_read(tmp_path):
    class UnreadSessions:
        def list_history_versions(self, addresses):
            raise AssertionError("the caller already knows the generation")

        async def run_async(self, function, *arguments, **keyword_arguments):
            return function(*arguments, **keyword_arguments)

    write_bootstrap_marker(tmp_path)
    owner = UsageRecorder(tmp_path / "model-usage.db", session_source=UnreadSessions())
    try:
        await owner.start(
            model="p/m",
            kind="chat",
            agent_id="agent",
            session_id="session",
            session_generation_id="generation-one",
            owner_name="extension",
            group_id="group",
            session_owner_name="",
        )
        [record] = read_ledger(owner)[1]
        assert record.session_generation_id == "generation-one"
        assert record.session_owner_name == ""
    finally:
        owner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored", ["estimator_version=NULL", "estimated_tokens=-20000", "samples=9223372036854775807"]
)
async def test_unusable_input_estimate_calibration_starts_afresh(recorder, stored):
    model = "openai/gpt::openai:subscription"
    for _ in range(40):
        recorder.record_input_estimate(model, measured=50_000, estimated=100_000)
    assert recorder.input_estimate_factor(model) < 0.6
    path = recorder.database.path
    recorder.close()
    with sqlite3.connect(path) as connection:
        connection.execute(f"UPDATE input_estimate_calibration SET {stored}")
    reopened = UsageRecorder(path)
    try:
        assert reopened.input_estimate_factor(model) == 1.0
        call = await reopened.start(model=model, kind="chat")
        await reopened.finish(call, {"input_tokens": 120_000}, input_estimate=(model, 100_000))
        assert 1.0 < reopened.input_estimate_factor(model) < 1.2
        assert read_ledger(reopened)[1][0].status == "completed"
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_execution_totals_backfill_and_source_writes_remain_atomic(tmp_path, monkeypatch):
    from core.usage import _execution_totals
    from core.usage import usage as owner

    write_bootstrap_marker(tmp_path)
    spec = owner.usage_database_spec
    monkeypatch.setattr(
        owner,
        "usage_database_spec",
        lambda path: replace(
            spec(path),
            schema_sql=spec(path).schema_sql.removesuffix(_execution_totals.SCHEMA_SQL),
            migrations=(),
        ),
    )
    old = UsageRecorder(tmp_path / "model-usage.db")
    call = await old.start(model="p/model", kind="chat", owner_name="factory", group_id="group")
    await old.finish(call, {"input_tokens": 2, "output_tokens": 3, "reported_cost_usd": 0.1})
    old.close()
    monkeypatch.setattr(owner, "usage_database_spec", spec)
    current = UsageRecorder(tmp_path / "model-usage.db")
    try:
        total = await current.execution_totals("factory", "group")
        assert total["input_tokens"] == 2 and total["cost_usd"] == 0.1
        page = await current.execution_changes("factory")
        assert len(page["groups"]) == 1

        # A failed source write rolls back both the source and its projection.
        def rolled_back(connection):
            connection.execute("UPDATE usage_calls SET status = 'started' WHERE id = ?", (call,))
            raise ValueError("test-owned-rollback")

        with pytest.raises(ValueError):
            current.database.write(rolled_back)
        assert await current.execution_totals("factory", "group") == total
        await current.update(call, {"input_tokens": 7, "reported_cost_usd": 0.01})
        assert (await current.execution_totals("factory", "group"))["cost_usd"] == 0.01
    finally:
        current.close()
