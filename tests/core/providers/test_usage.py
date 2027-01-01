"""Usage: the live Provider usage report (fetch, parse, cache, fail-open)."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from functools import wraps
from typing import Any, override

import httpx
import pytest

from core.providers._claude_agent_usage import ClaudeAgentUsage
from core.providers._usage_types import _PRIMARY_FALLBACK_LABEL
from core.providers.accounts import ProviderAccount
from core.providers.errors import ProviderError
from core.providers.openai import CODEX_EXTRA_HEADERS
from core.providers.token_getter import COPILOT_EDITOR_VERSION, COPILOT_INTEGRATION_ID
from core.providers.usage import (
    COPILOT_USAGE_URL,
    ProviderUsageService,
    ProviderUsageSnapshot,
    UsageCredits,
    UsageReport,
    UsageTransport,
    UsageWindow,
    clamp_percent,
)
from tests.core.providers.usage_test_support import (
    OLLAMA_BODY,
    OPENAI_BODY,
    OPENROUTER_CREDITS_BODY,
    OPENROUTER_KEY_BODY,
    USAGE_RESPONSES,
    FakeResponse,
    FakeTransport,
    usage_runtime,
)


class HangingTransport:
    async def get(
        self, url: str, *, headers: Any, timeout: float, params: Any = None
    ) -> FakeResponse:
        await asyncio.sleep(10)
        return FakeResponse()  # pragma: no cover


class BlockingTransport:
    def __init__(self, response: FakeResponse) -> None:
        self._response = response
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def get(
        self, url: str, *, headers: Any, timeout: float, params: Any = None
    ) -> FakeResponse:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self._response


class RaisingTransport:
    async def get(
        self, url: str, *, headers: Any, timeout: float, params: Any = None
    ) -> FakeResponse:
        raise RuntimeError("Credentials for private_account_sentinel are missing")


def _iso(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(epoch_seconds, UTC).isoformat()


async def _report(
    transport: UsageTransport, *provider_ids: str, **service_options: Any
) -> UsageReport:
    service = ProviderUsageService(
        usage_runtime(*provider_ids), transport=transport, **service_options
    )
    try:
        return await service.report()
    finally:
        await service.aclose()


_OPENROUTER_CAP_WINDOW = UsageWindow(
    label="API key spending cap",
    used_percent=75.0,
    reset_at="2026-08-20T00:00:00+00:00",
    used_units=75.0,
    remaining_units=25.0,
    total_units=100.0,
    unit="USD",
)
_OPENROUTER_CREDITS = UsageCredits(enabled=True, balance=37.5, unit="USD")
_OPENROUTER_HEADERS = {"Authorization": "Bearer or-secret", "X-OpenRouter-Title": "vBot"}


@pytest.mark.parametrize(
    ("provider_id", "expected_calls", "expected"),
    [
        pytest.param(
            "openai",
            [
                (
                    "https://chatgpt.com/backend-api/wham/usage",
                    {
                        "Authorization": "Bearer access-token",
                        "chatgpt-account-id": "acct-123",
                        **CODEX_EXTRA_HEADERS,
                    },
                )
            ],
            ProviderUsageSnapshot(
                connection="openai:subscription",
                account="default",
                display_name="OpenAI",
                plan="Plus",
                windows=[
                    UsageWindow(
                        label="5h",
                        role="primary",
                        used_percent=42.5,
                        reset_at=_iso(1_750_000_000),
                        window_seconds=18_000,
                    ),
                    UsageWindow(
                        label="Week",
                        role="secondary",
                        used_percent=12.0,
                        reset_at=_iso(1_750_600_000),
                        window_seconds=604_800,
                    ),
                ],
            ),
            id="openai",
        ),
        # The Copilot probe authenticates with the stored GitHub OAuth token.
        pytest.param(
            "github-copilot",
            [
                (
                    COPILOT_USAGE_URL,
                    {
                        "Authorization": "token gho_example",
                        "Accept": "application/json",
                        "Copilot-Integration-Id": COPILOT_INTEGRATION_ID,
                        "Editor-Version": COPILOT_EDITOR_VERSION,
                    },
                )
            ],
            ProviderUsageSnapshot(
                connection="github-copilot:oauth",
                account="default",
                display_name="GitHub Copilot",
                plan="individual",
                windows=[
                    UsageWindow(
                        label="Premium",
                        used_percent=25.0,
                        reset_at="2026-07-01T00:00:00+00:00",
                        used_units=75.0,
                        remaining_units=225.0,
                        total_units=300.0,
                        unit="interactions",
                        unlimited=False,
                    ),
                    UsageWindow(
                        label="Chat",
                        used_percent=0.0,
                        reset_at="2026-07-01T00:00:00+00:00",
                        unlimited=True,
                    ),
                ],
            ),
            id="github-copilot",
        ),
        pytest.param(
            "ollama-cloud",
            [
                (
                    "https://ollama.com/api/balance",
                    {"Authorization": "Bearer ollama-secret", "Accept": "application/json"},
                )
            ],
            ProviderUsageSnapshot(
                connection="ollama-cloud:api-key",
                account="default",
                display_name="Ollama Cloud",
                windows=[
                    UsageWindow(
                        label="5h",
                        used_percent=0.53,
                        reset_at="2026-10-08T14:00:00+00:00",
                        window_seconds=18_000,
                    ),
                    UsageWindow(
                        label="Week",
                        used_percent=5.62,
                        reset_at="2026-10-12T00:00:00+00:00",
                        window_seconds=604_800,
                    ),
                ],
                credits=UsageCredits(enabled=False, balance=0.0, unit="USD"),
            ),
            id="ollama-cloud",
        ),
        # Only one MiniMax-M entry has both counters: (1000 - 250) / 1000.
        pytest.param(
            "minimax",
            [
                (
                    "https://api.minimaxi.com/v1/token_plan/remains",
                    {"Authorization": "Bearer access-token"},
                )
            ],
            ProviderUsageSnapshot(
                connection="minimax:api-key",
                account="default",
                display_name="MiniMax",
                plan="Token Plan",
                windows=[
                    UsageWindow(
                        label="MiniMax-M2 (24h)",
                        used_percent=75.0,
                        reset_at=_iso(1_750_600_000),
                        window_seconds=86_400,
                        used_units=750.0,
                        remaining_units=250.0,
                        total_units=1000.0,
                        unit="requests",
                    )
                ],
            ),
            id="minimax",
        ),
        # Cap used = (100 - 25) / 100; balance = 50 - 12.5.
        pytest.param(
            "openrouter",
            [
                ("https://openrouter.ai/api/v1/credits", _OPENROUTER_HEADERS),
                ("https://openrouter.ai/api/v1/key", _OPENROUTER_HEADERS),
            ],
            ProviderUsageSnapshot(
                connection="openrouter:api-key",
                account="default",
                display_name="OpenRouter",
                windows=[_OPENROUTER_CAP_WINDOW],
                credits=_OPENROUTER_CREDITS,
            ),
            id="openrouter",
        ),
        pytest.param(
            "opencode-go",
            [
                (
                    "https://opencode.ai/inference/go/v1/usage",
                    {
                        "User-Agent": "vBot",
                        "Authorization": "Bearer go-secret",
                        "Accept": "application/json",
                    },
                )
            ],
            ProviderUsageSnapshot(
                connection="opencode-go:api-key",
                account="default",
                display_name="OpenCode Go",
                windows=[
                    UsageWindow(
                        label="5h",
                        used_percent=0.0,
                        reset_at="2026-10-08T13:30:41+00:00",
                        window_seconds=18_000,
                    ),
                    UsageWindow(
                        label="Week",
                        used_percent=1.0,
                        reset_at="2026-10-12T00:00:00+00:00",
                        window_seconds=604_800,
                    ),
                    UsageWindow(
                        label="Month", used_percent=41.0, reset_at="2026-10-30T17:56:11+00:00"
                    ),
                ],
            ),
            id="opencode-go",
        ),
    ],
)
@pytest.mark.asyncio
async def test_report_fetches_and_normalizes_each_supported_connection(
    provider_id: str,
    expected_calls: list[tuple[str, dict[str, str]]],
    expected: ProviderUsageSnapshot,
) -> None:
    transport = FakeTransport(USAGE_RESPONSES)

    report = await _report(transport, provider_id)

    assert report.providers == [expected]
    assert transport.calls == expected_calls


@pytest.mark.asyncio
async def test_minimax_readings_follow_the_model_across_reordered_and_equal_reports() -> None:
    base = {"current_interval_minutes": 300, "total": 100}
    first = {**base, "model_name": "MiniMax-M2", "remaining": 80}
    second = {**first, "model_name": "MiniMax-M2.7"}
    third = {**base, "model_name": "MiniMax-M3", "remaining": 60}
    for rows, third_percent in (
        ([first, second, third], 40.0),
        ([third, second, first, first], 40.0),
        ([first, second, {**third, "remaining": 80}], 20.0),
        ([third, first, {**third, "remaining": 10}, second, third], None),
    ):
        response = FakeResponse(payload={"model_remains": rows})
        [snapshot] = (
            await _report(FakeTransport({"/token_plan/remains": response}), "minimax")
        ).providers
        expected = [
            ("MiniMax-M2 (5h)", 20.0),
            ("MiniMax-M2.7 (5h)", 20.0),
        ]
        if third_percent is None:
            assert snapshot.warning and "MiniMax-M3" in snapshot.warning
        else:
            expected.append(("MiniMax-M3 (5h)", third_percent))
            assert snapshot.warning is None
        assert [(window.label, window.used_percent) for window in snapshot.windows] == expected


def _openrouter_key(**changes: Any) -> dict[str, FakeResponse]:
    key_body = {"data": {**OPENROUTER_KEY_BODY["data"], **changes}}
    return {
        "/credits": FakeResponse(payload=OPENROUTER_CREDITS_BODY),
        "/key": FakeResponse(payload=key_body),
    }


_UNSUPPORTED_SHAPE = {"windows": [], "error": "Unsupported response shape"}


@pytest.mark.parametrize(
    ("provider_id", "responses", "expected"),
    [
        pytest.param(
            "openai",
            FakeResponse(
                payload={
                    "rate_limit": {
                        "primary_window": {"used_percent": 150, "reset_at": 1_750_000_000_000},
                        "secondary_window": {
                            "used_percent": -5,
                            "limit_window_seconds": 86_400,
                            "reset_at": "nope",
                        },
                    }
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label=_PRIMARY_FALLBACK_LABEL,
                        role="primary",
                        used_percent=100.0,
                        reset_at=_iso(1_750_000_000),
                    ),
                    UsageWindow(
                        label="Day", role="secondary", used_percent=0.0, window_seconds=86_400
                    ),
                ]
            },
            id="openai-clamped-millisecond-reset-and-day-window",
        ),
        pytest.param(
            "openai",
            FakeResponse(
                payload={
                    "rate_limit": {
                        "primary_window": {"used_percent": 3, "limit_window_seconds": 18_000}
                    }
                }
            ),
            {
                "windows": [
                    UsageWindow(label="5h", role="primary", used_percent=3.0, window_seconds=18_000)
                ]
            },
            id="openai-primary-window-only",
        ),
        pytest.param(
            "openai",
            FakeResponse(
                payload={
                    "rate_limit": {
                        "primary_window": {"used_percent": 3, "limit_window_seconds": 10**400}
                    },
                    "credits": {"has_credits": True, "balance": 12},
                }
            ),
            {
                "windows": [
                    UsageWindow(label=_PRIMARY_FALLBACK_LABEL, role="primary", used_percent=3.0)
                ],
                "credits": UsageCredits(enabled=True, balance=12.0),
                "error": None,
            },
            id="openai-unrepresentable-duration-keeps-other-measurements",
        ),
        # The live body reports the balance as a string gated by ``has_credits``.
        pytest.param(
            "openai",
            FakeResponse(
                payload={
                    "credits": {"has_credits": True, "balance": "0.25"},
                    "rate_limit": {
                        "secondary_window": {"used_percent": 1, "limit_window_seconds": 1_800}
                    },
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label="0.5h", role="secondary", used_percent=1.0, window_seconds=1_800
                    )
                ],
                "credits": UsageCredits(enabled=True, balance=0.25),
            },
            id="openai-string-credit-balance-and-sub-day-window",
        ),
        pytest.param(
            "openai",
            FakeResponse(
                payload={
                    "rate_limit": {
                        "secondary_window": {"used_percent": 1, "limit_window_seconds": 1_209_600}
                    }
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label="336h", role="secondary", used_percent=1.0, window_seconds=1_209_600
                    )
                ]
            },
            id="openai-two-week-window",
        ),
        pytest.param(
            "openai",
            FakeResponse(
                payload={
                    "credits": {"has_credits": False, "balance": "0"},
                    "rate_limit": {"secondary_window": {"used_percent": 1}},
                }
            ),
            {
                "windows": [
                    UsageWindow(label="Secondary limit", role="secondary", used_percent=1.0)
                ],
                "credits": UsageCredits(enabled=False, balance=0.0),
            },
            id="openai-disabled-credits-and-unlabelled-window",
        ),
        # Neither windows, enabled credits nor an error: omitted from the report.
        pytest.param(
            "openai", FakeResponse(payload={"plan_type": "Plus"}), None, id="openai-no-windows"
        ),
        pytest.param(
            "github-copilot",
            FakeResponse(payload={"copilot_plan": "business"}),
            None,
            id="copilot-no-quota-snapshots",
        ),
        pytest.param(
            "github-copilot",
            FakeResponse(
                payload={
                    "quota_snapshots": {
                        "chat": {"unlimited": True, "percent_remaining": -1},
                        "premium_interactions": {"unlimited": False},
                    }
                }
            ),
            {"windows": [UsageWindow(label="Chat", used_percent=None, unlimited=True)]},
            id="copilot-unlimited-without-usage",
        ),
        pytest.param(
            "github-copilot",
            FakeResponse(
                payload={
                    "quota_snapshots": {
                        "premium_interactions": {
                            "entitlement": 300,
                            "remaining": 0,
                            "percent_remaining": 100,
                        },
                        "chat": {"entitlement": 3, "remaining": 2, "percent_remaining": 66},
                    }
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label="Chat",
                        used_percent=34,
                        used_units=1,
                        remaining_units=2,
                        total_units=3,
                        unit="interactions",
                    ),
                ],
                "error": None,
                "has_warning": True,
            },
            id="copilot-conflict-does-not-hide-a-rounded-window",
        ),
        pytest.param(
            "github-copilot",
            FakeResponse(
                payload={
                    "quota_snapshots": {
                        "premium_interactions": {"entitlement": 300, "remaining": 225},
                        "chat": {"entitlement": 100, "remaining": 110, "percent_remaining": 75},
                    }
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label="Premium",
                        used_percent=25,
                        used_units=75,
                        remaining_units=225,
                        total_units=300,
                        unit="interactions",
                    ),
                    UsageWindow(label="Chat", used_percent=25),
                ]
            },
            id="copilot-independent-counter-and-percentage-evidence",
        ),
        pytest.param(
            "github-copilot",
            FakeResponse(
                payload={
                    "quota_snapshots": {
                        "premium_interactions": {
                            "entitlement": 300,
                            "remaining": 0,
                            "percent_remaining": "?",
                        },
                        "chat": {"entitlement": 300, "remaining": 300},
                    }
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label="Premium",
                        used_percent=100,
                        used_units=300,
                        remaining_units=0,
                        total_units=300,
                        unit="interactions",
                    ),
                    UsageWindow(
                        label="Chat",
                        used_percent=0,
                        used_units=0,
                        remaining_units=300,
                        total_units=300,
                        unit="interactions",
                    ),
                ]
            },
            id="copilot-count-only-boundaries",
        ),
        # The activity-history shape ``/api/usage`` returns since 2026-10-07.
        pytest.param(
            "ollama-cloud",
            FakeResponse(payload={"range": "7d", "totals": {"request_count": 3}, "buckets": []}),
            _UNSUPPORTED_SHAPE,
            id="ollama-no-included-object",
        ),
        pytest.param(
            "ollama-cloud",
            FakeResponse(
                payload={"included": {"session": {"remaining_percent": "75", "resets_at": None}}}
            ),
            _UNSUPPORTED_SHAPE,
            id="ollama-non-numeric-remaining",
        ),
        pytest.param(
            "ollama-cloud",
            FakeResponse(
                payload={
                    "included": {"session": {"remaining_percent": 0}, "weekly": {}},
                    "purchased": {"balance_usd": 4.25},
                }
            ),
            {
                "windows": [UsageWindow(label="5h", used_percent=100, window_seconds=18000)],
                "credits": UsageCredits(enabled=True, balance=4.25, unit="USD"),
            },
            id="ollama-missing-weekly-percentage",
        ),
        pytest.param(
            "ollama-cloud",
            FakeResponse(payload={"included": {}, "purchased": {"balance_usd": 0}}),
            {"windows": [], "credits": UsageCredits(enabled=False, balance=0, unit="USD")},
            id="ollama-depleted-balance-only",
        ),
        # Documented monthly-credit plans; not live-verified.
        pytest.param(
            "ollama-cloud",
            FakeResponse(
                payload={
                    "included": {
                        "balance_usd": 15.0,
                        "allowance_usd": 20.0,
                        "session": None,
                        "weekly": None,
                        "period": {
                            "from": "2026-10-01T00:00:00Z",
                            "until": "2026-11-01T00:00:00Z",
                        },
                    },
                    "purchased": {"balance_usd": 4.5},
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label="Month",
                        used_percent=25.0,
                        reset_at="2026-11-01T00:00:00+00:00",
                        used_units=5.0,
                        remaining_units=15.0,
                        total_units=20.0,
                        unit="USD",
                    )
                ],
                "credits": UsageCredits(enabled=True, balance=4.5, unit="USD"),
            },
            id="ollama-monthly-credits-and-purchased-balance",
        ),
        pytest.param(
            "ollama-cloud",
            FakeResponse(payload={"included": {"balance_usd": 1.0, "allowance_usd": 0}}),
            _UNSUPPORTED_SHAPE,
            id="ollama-credits-without-allowance",
        ),
        pytest.param(
            "opencode-go",
            FakeResponse(
                payload={
                    "usage": {
                        "rolling": {
                            "status": "rate-limited",
                            "percent": 99.5,
                            "resetsAt": "2026-10-08T13:30:41.000Z",
                        },
                        "weekly": {"percent": 10},
                        "monthly": {"resetsAt": "2026-10-30T17:56:11.000Z"},
                    }
                }
            ),
            {
                "windows": [
                    UsageWindow(
                        label="5h",
                        used_percent=100.0,
                        reset_at="2026-10-08T13:30:41+00:00",
                        window_seconds=18_000,
                    )
                ]
            },
            id="opencode-go-rate-limited-window",
        ),
        pytest.param(
            "opencode-go",
            FakeResponse(payload={"usage": {"weekly": {"status": "ok", "percent": 1}}}),
            _UNSUPPORTED_SHAPE,
            id="opencode-go-window-without-reset",
        ),
        # A key without a Go subscription (403 EntitlementError, from source).
        pytest.param(
            "opencode-go",
            FakeResponse(status_code=403),
            {"error": "HTTP 403"},
            id="opencode-go-without-subscription",
        ),
        pytest.param(
            "minimax",
            FakeResponse(payload={"unexpected": True}),
            _UNSUPPORTED_SHAPE,
            id="minimax-no-model-remains",
        ),
        pytest.param(
            "minimax",
            FakeResponse(
                payload={
                    "model_remains": [
                        {"model_name": "MiniMax-Text-01", "current_interval_total_count": 5},
                        {"model_name": "MiniMax-M1", "current_interval_total_count": 10},
                        {
                            "model_name": "MiniMax-M2",
                            "current_interval_total_count": 10,
                            "current_interval_remain_count": 11,
                        },
                        {
                            "model_name": "MiniMax-M3",
                            "current_interval_total_count": 10,
                            "current_interval_remain_count": -1,
                        },
                    ]
                }
            ),
            _UNSUPPORTED_SHAPE,
            id="minimax-no-complete-chat-model",
        ),
        pytest.param(
            "openrouter",
            _openrouter_key(limit=None),
            {"windows": [], "credits": _OPENROUTER_CREDITS},
            id="openrouter-no-cap-limit",
        ),
        # remaining > limit means the cap rolled over; the ratio is meaningless.
        pytest.param(
            "openrouter",
            _openrouter_key(limit_remaining=120.0),
            {"windows": [], "credits": _OPENROUTER_CREDITS},
            id="openrouter-rolled-over-cap",
        ),
        pytest.param(
            "openrouter",
            _openrouter_key(limit_reset="not-a-date"),
            {"windows": [UsageWindow(**{**_OPENROUTER_CAP_WINDOW.to_dict(), "reset_at": None})]},
            id="openrouter-non-iso-reset",
        ),
        pytest.param(
            "openrouter",
            _openrouter_key(limit_reset="0001-01-01T00:00:00+01:00"),
            {
                "windows": [UsageWindow(**{**_OPENROUTER_CAP_WINDOW.to_dict(), "reset_at": None})],
                "credits": _OPENROUTER_CREDITS,
                "error": None,
            },
            id="openrouter-unrepresentable-utc-reset-keeps-other-measurements",
        ),
        pytest.param(
            "openrouter",
            {
                "/credits": FakeResponse(payload=OPENROUTER_CREDITS_BODY),
                "/key": FakeResponse(status_code=500),
            },
            {"windows": [], "credits": _OPENROUTER_CREDITS, "error": None},
            id="openrouter-key-failure-degrades-to-credits",
        ),
        pytest.param(
            "openrouter",
            {
                "/credits": FakeResponse(payload={"data": {"total_usage": None}}),
                "/key": FakeResponse(payload=OPENROUTER_KEY_BODY),
            },
            {
                "windows": [_OPENROUTER_CAP_WINDOW],
                "credits": None,
                "error": None,
                "has_warning": True,
            },
            id="openrouter-unknown-balance-keeps-key-budget",
        ),
        pytest.param(
            "openrouter",
            {
                "/credits": FakeResponse(status_code=500),
                "/key": FakeResponse(payload=OPENROUTER_KEY_BODY),
            },
            {"error": "HTTP 500"},
            id="openrouter-credits-failure",
        ),
        pytest.param(
            "openrouter",
            FakeResponse(payload={"data": {"total_credits": 1e308, "total_usage": -1e308}}),
            _UNSUPPORTED_SHAPE,
            id="openrouter-unrepresentable-balance",
        ),
        pytest.param(
            "openrouter",
            FakeResponse(307, OPENROUTER_CREDITS_BODY),
            {"error": "HTTP 307"},
            id="openrouter-redirect-is-not-a-balance",
        ),
    ],
)
@pytest.mark.asyncio
async def test_report_projects_upstream_body_variants(
    provider_id: str,
    responses: FakeResponse | dict[str, FakeResponse],
    expected: dict[str, Any] | None,
) -> None:
    report = await _report(FakeTransport(responses), provider_id)

    if expected is None:
        assert report.providers == []
        return
    [snapshot] = report.providers
    fields = expected.copy()
    assert bool(snapshot.warning) is fields.pop("has_warning", False)
    assert {field: getattr(snapshot, field) for field in fields} == fields


def test_clamp_percent_bounds_and_rejects_non_numbers() -> None:
    assert clamp_percent(150) == 100.0
    assert clamp_percent(-5) == 0.0
    assert clamp_percent(42.5) == 42.5
    assert clamp_percent("nope") == 0.0
    assert clamp_percent(True) == 0.0


@pytest.mark.parametrize(
    ("provider_id", "transport", "error"),
    [
        pytest.param("ollama-cloud", HangingTransport(), "Timeout", id="timeout"),
        pytest.param(
            "ollama-cloud",
            FakeTransport(FakeResponse(status_code=503)),
            "HTTP 503",
            id="http-status",
        ),
        pytest.param(
            "ollama-cloud", FakeTransport(FakeResponse()), "Invalid response", id="invalid-json"
        ),
        pytest.param("ollama-cloud", RaisingTransport(), "Unavailable", id="unexpected-error"),
        # The OAuth Connection's token getter cannot refresh, so the 401 stands.
        pytest.param(
            "openai",
            FakeTransport(FakeResponse(status_code=401)),
            "HTTP 401",
            id="oauth-401-without-refresh",
        ),
    ],
)
@pytest.mark.asyncio
async def test_report_fails_open_into_an_error_snapshot(
    provider_id: str,
    transport: UsageTransport,
    error: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = usage_runtime(provider_id)
    account_id = "default" if provider_id == "openai" else "private_account_sentinel"
    runtime.provider_credentials.accounts = [ProviderAccount(account_id, True, "data_dir")]
    service = ProviderUsageService(runtime, transport=transport, timeout=0.01)
    try:
        report = await service.report()
    finally:
        await service.aclose()

    assert [snapshot.error for snapshot in report.providers] == [error]
    assert all(snapshot.account == account_id for snapshot in report.providers)
    assert account_id not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        ("success", None),
        ("rejected_again", "HTTP 401"),
        ("forbidden", "HTTP 403"),
        ("refresh_failure", "Unavailable"),
    ],
)
async def test_usage_recovers_oauth_once_and_rebuilds_account_headers(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    error: str | None,
) -> None:
    class Getter:
        token = "old-test-token"
        account = "old-test-account"
        refreshes = 0

        async def __call__(self) -> str:
            return self.token

        async def refresh_after_rejection(
            self, rejected: str, *, status_code: int, response_body: str
        ) -> str | None:
            if status_code != 401:
                return None
            assert rejected == "old-test-token"
            self.refreshes += 1
            if outcome == "refresh_failure":
                raise ProviderError("test refresh unavailable", retryable=True)
            self.token = "new-test-token"
            self.account = "new-test-account"
            return self.token

    class Transport:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        async def get(
            self, url: str, *, headers: Any, timeout: float, params: Any = None
        ) -> FakeResponse:
            self.calls.append(dict(headers))
            if len(self.calls) == 1:
                return FakeResponse(403 if outcome == "forbidden" else 401)
            return FakeResponse(401 if outcome == "rejected_again" else 200, OPENAI_BODY)

    runtime = usage_runtime("openai")
    getter = Getter()
    monkeypatch.setattr(runtime, "get_connection_token_getter", lambda _connection: getter)
    monkeypatch.setattr(
        runtime,
        "get_connection_token_extra",
        lambda _connection: {"chatgpt_account_id": getter.account},
    )
    transport = Transport()
    service = ProviderUsageService(runtime, transport=transport)
    try:
        report = await service.report()
    finally:
        await service.aclose()

    assert [snapshot.error for snapshot in report.providers] == [error]
    assert getter.refreshes == (0 if outcome == "forbidden" else 1)
    assert len(transport.calls) == (2 if outcome in {"success", "rejected_again"} else 1)
    if len(transport.calls) == 2:
        assert transport.calls[1]["Authorization"] == "Bearer new-test-token"
        assert transport.calls[1]["chatgpt-account-id"] == "new-test-account"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", ["openai", "claude-agent"])
async def test_report_never_probes_an_unusable_connection(provider_id: str) -> None:
    transport = FakeTransport(USAGE_RESPONSES)
    service = ProviderUsageService(
        usage_runtime(provider_id, usable=False),
        transport=transport,
        claude_usage=lambda: (None, (UsageWindow(label="5h", used_percent=50),)),
    )

    report = await service.report()

    assert report.providers == []
    assert transport.calls == []


@pytest.mark.asyncio
async def test_report_probes_only_the_requested_connections() -> None:
    transport = FakeTransport(USAGE_RESPONSES)
    runtime = usage_runtime("openai", "minimax")
    runtime.provider_credentials.accounts.extend(
        [
            ProviderAccount("empty", False, "data_dir"),
            ProviderAccount("work", True, "data_dir"),
        ]
    )
    service = ProviderUsageService(runtime, transport=transport)

    exact = await service.report(connections=["minimax:api-key:work"])
    assert [snapshot.account for snapshot in exact.providers] == ["work"]
    report = await service.report(connections=["minimax:api-key", "minimax:api-key:work"])

    assert [(s.connection, s.account) for s in report.providers] == [
        ("minimax:api-key", "default"),
        ("minimax:api-key", "work"),
    ]
    assert [url for url, _headers in transport.calls] == [
        "https://api.minimaxi.com/v1/token_plan/remains",
        "https://api.minimaxi.com/v1/token_plan/remains",
    ]


@pytest.mark.parametrize(
    ("provider_id", "response", "ttl"),
    [
        pytest.param(
            "openai", FakeResponse(payload=OPENAI_BODY), 10.0, id="success-for-ten-seconds"
        ),
        # Ollama asks for at most one usage request per minute.
        pytest.param(
            "ollama-cloud",
            FakeResponse(payload=OLLAMA_BODY),
            60.0,
            id="ollama-success-for-sixty-seconds",
        ),
        pytest.param("openai", FakeResponse(status_code=429), 60.0, id="error-for-sixty-seconds"),
        pytest.param(
            "openai",
            FakeResponse(429, headers={"retry-after": "180"}),
            180.0,
            id="long-provider-wait",
        ),
        pytest.param(
            "openai",
            FakeResponse(503, headers={"retry-after": "45"}),
            60.0,
            id="short-provider-wait",
        ),
        pytest.param(
            "openai",
            FakeResponse(429, headers={"retry-after": "invalid"}),
            60.0,
            id="invalid-provider-wait",
        ),
    ],
)
@pytest.mark.asyncio
async def test_report_caches_each_snapshot_until_its_ttl(
    provider_id: str, response: FakeResponse, ttl: float
) -> None:
    transport = FakeTransport(response)
    now = 1000.0
    service = ProviderUsageService(
        usage_runtime(provider_id), transport=transport, monotonic=lambda: now
    )

    first = await service.report()
    first_snapshot = first.to_dict()["providers"]
    first.providers[0].windows.clear()
    now = 1000.0 + ttl - 0.1
    cached = await service.report()
    assert len(transport.calls) == 1
    now = 1000.0 + ttl
    await service.report()

    assert cached.to_dict()["providers"] == first_snapshot
    assert len(transport.calls) == 2


@pytest.mark.parametrize("failure", [TimeoutError(), OSError(), httpx.ReadError("read")])
@pytest.mark.asyncio
async def test_openrouter_keeps_the_balance_when_the_optional_key_probe_fails(
    failure: Exception,
) -> None:
    class KeyFailure(FakeTransport):
        @override
        async def get(
            self, url: str, *, headers: Any, timeout: float, params: Any = None
        ) -> FakeResponse:
            if url.endswith("/key"):
                raise failure
            return await super().get(url, headers=headers, timeout=timeout, params=params)

    [snapshot] = (await _report(KeyFailure(USAGE_RESPONSES), "openrouter")).providers
    assert snapshot.credits == _OPENROUTER_CREDITS and not snapshot.windows and not snapshot.error


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.asyncio
async def test_usage_honors_endpoint_waits_without_blocking_other_measurements(status: int) -> None:
    start = datetime(2030, 5, 8, 12, tzinfo=UTC)
    now = 0
    wait = FakeResponse(
        status,
        headers={"retry-after": format_datetime(start + timedelta(seconds=180), usegmt=True)},
    )
    transport = FakeTransport({**USAGE_RESPONSES, "wham/usage": wait, "/key": wait})
    service = ProviderUsageService(
        usage_runtime("openai", "openrouter"),
        transport=transport,
        monotonic=lambda: now,
        clock=lambda: start + timedelta(seconds=now),
    )
    for now in (0, 60, 120):
        primary, partial = (await service.report()).providers
        assert primary.error and "12:03" in primary.error
        assert partial.credits == _OPENROUTER_CREDITS and not partial.windows and not partial.error
        if now == 0:
            transport._responses.update(USAGE_RESPONSES)
    assert sum(url.endswith("/credits") for url, _ in transport.calls) == 3
    assert len(transport.calls) == 5
    now = 180
    primary, full = (await service.report()).providers
    assert not primary.error and primary.windows and full.windows
    assert len(transport.calls) == 8


@pytest.mark.asyncio
async def test_report_coalesces_concurrent_fetches_per_connection() -> None:
    transport = BlockingTransport(FakeResponse(payload=OPENAI_BODY))
    service = ProviderUsageService(usage_runtime("openai"), transport=transport)

    first = asyncio.create_task(service.report())
    await transport.started.wait()
    second = asyncio.create_task(service.report())
    await asyncio.sleep(0)
    transport.release.set()
    first_report, second_report = await asyncio.gather(first, second)

    assert transport.calls == 1
    assert first_report.providers[0].windows == second_report.providers[0].windows


@pytest.mark.asyncio
async def test_report_fans_out_across_providers_failing_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OpenAI succeeds, Copilot returns 401, MiniMax succeeds.
    transport = FakeTransport(
        {**USAGE_RESPONSES, "copilot_internal/user": FakeResponse(status_code=401)}
    )

    runtime = usage_runtime("openai", "github-copilot", "minimax")
    loop_thread = threading.get_ident()

    def require_worker(call: Any) -> Any:
        @wraps(call)
        def checked(*args: Any) -> Any:
            assert threading.get_ident() != loop_thread
            return call(*args)

        return checked

    for owner, methods in (
        (runtime.provider_credentials, ("is_usable", "list_accounts")),
        (runtime, ("get_connection_token_getter", "get_connection_token_extra")),
    ):
        for method in methods:
            monkeypatch.setattr(owner, method, require_worker(getattr(owner, method)))
    service = ProviderUsageService(runtime, transport=transport)
    try:
        report = await service.report()
    finally:
        await service.aclose()

    by_connection = {snapshot.connection: snapshot for snapshot in report.providers}
    assert set(by_connection) == {
        "openai:subscription",
        "github-copilot:oauth",
        "minimax:api-key",
    }
    assert by_connection["openai:subscription"].error is None
    assert by_connection["github-copilot:oauth"].error == "HTTP 401"
    assert by_connection["minimax:api-key"].windows[0].used_percent == 75.0


@pytest.mark.asyncio
async def test_observation_listener_failure_preserves_report_and_other_listeners() -> None:
    service = ProviderUsageService(
        usage_runtime("openai"), transport=FakeTransport(FakeResponse(payload=OPENAI_BODY))
    )
    observed: list[dict[str, Any]] = []

    def fail(_observation: dict[str, Any]) -> None:
        raise RuntimeError("mock subscriber disconnected")

    service.subscribe_observations(fail)
    service.subscribe_observations(observed.append)
    try:
        [snapshot] = (await service.report()).providers
        assert snapshot.error is None
        assert observed == service.observations()
        assert observed[0]["windows"] == [window.to_dict() for window in snapshot.windows]
    finally:
        await service.aclose()


@pytest.mark.parametrize("event", [[], {"rate_limit_type": "five_hour", "status": []}])
def test_native_claude_ignores_malformed_quota_events(event: object) -> None:
    observed = ClaudeAgentUsage()
    observed.observe({"rate_limit_type": "five_hour", "status": "allowed", "utilization": 0.2})
    valid = observed.observation()
    assert valid[1][0].used_percent == 20.0

    observed.observe(event)

    assert observed.observation() == valid


@pytest.mark.asyncio
async def test_native_claude_usage_is_passive_current_and_expires_without_inventing_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 7, tzinfo=UTC)
    tick = 0.0
    observed = ClaudeAgentUsage(clock=lambda: now, monotonic=lambda: tick)
    runtime = usage_runtime("claude-agent")
    transport = FakeTransport({})

    def forbidden_auth(_connection: Any) -> Any:
        raise AssertionError("Passive usage cannot request native login or tokens")

    monkeypatch.setattr(runtime, "get_connection_token_getter", forbidden_auth)
    monkeypatch.setattr(runtime, "get_connection_token_extra", forbidden_auth)
    service = ProviderUsageService(runtime, transport=transport, claude_usage=observed.observation)
    try:
        assert (await service.report()).providers == []
        for window_type, status, utilization, reset in (
            ("five_hour", "allowed", 0.25, now.timestamp() + 60),
            ("seven_day", "allowed_warning", 0.6, now.timestamp() + 3600),
            ("seven_day_opus", "rejected", 1.2, now.timestamp() + 3600),
        ):
            observed.observe(
                {
                    "rate_limit_type": window_type,
                    "status": status,
                    "utilization": utilization,
                    "resets_at": reset,
                }
            )
        [snapshot] = (await service.report()).providers
        assert snapshot.connection == "claude-agent:subscription" and snapshot.account == "default"
        assert [window.used_percent for window in snapshot.windows] == [25.0, 60.0, 100.0]
        assert [window.window_seconds for window in snapshot.windows] == [18000, 604800, 604800]
        assert snapshot.windows[0].reset_at == _iso(int(now.timestamp()) + 60)
        # The report owns its list; callers cannot erase cached native facts.
        snapshot.windows.clear()
        observed.observe(
            {
                "rateLimitType": "five_hour",
                "status": "allowed",
                "utilization": 0.5,
                "resetsAt": now.timestamp() + 60,
            }
        )
        [updated] = (await service.report()).providers
        assert [window.used_percent for window in updated.windows] == [50.0, 60.0, 100.0]
        now = datetime.fromtimestamp(now.timestamp() + 60, UTC)
        [after_reset] = (await service.report()).providers
        assert [window.used_percent for window in after_reset.windows] == [60.0, 100.0]
        # Claude Code's real shape: per-window facts under the raw
        # `unifiedWindows`, a top-level entry without utilization. It is the
        # complete current set, so windows it no longer lists disappear.
        reset = int(now.timestamp()) + 600
        observed.observe(
            {
                "status": "allowed",
                "resets_at": reset,
                "rate_limit_type": "five_hour",
                "utilization": None,
                "raw": {
                    "status": "allowed",
                    "rateLimitType": "five_hour",
                    "unifiedWindows": {
                        "five_hour": {"utilization": 0.19, "resetsAt": reset, "status": "allowed"},
                        "seven_day": {"utilization": 0.71, "resetsAt": reset + 60},
                        "future_window": {"utilization": 0.5, "status": "allowed"},
                    },
                },
            }
        )
        [unified] = (await service.report()).providers
        assert [(window.label, window.used_percent) for window in unified.windows] == [
            ("5h", 19.0),
            ("Week", 71.0),
        ]
        assert unified.windows[0].reset_at == _iso(reset)
        measured = now
        now -= timedelta(hours=1)
        tick += 300
        update = {"rate_limit_type": "five_hour", "status": "allowed", "utilization": 0.2}
        for reading in (0.2, None):
            observed.observe({**update, "utilization": reading})
            assert observed.age_seconds() == 300
            assert observed.observation()[0] == measured
        observed.observe({**update, "rate_limit_type": "seven_day"})
        assert observed.age_seconds() == 0
        assert observed.observation()[0] == now
        observed.clear()
        assert (await service.report()).providers == []
        assert transport.calls == []
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("utilization", [True, float("nan"), -0.1, None])
async def test_native_claude_usage_omits_unmeasured_or_invalid_consumption(
    utilization: Any,
) -> None:
    observed = ClaudeAgentUsage()
    info = {"rate_limit_type": "seven_day", "status": "allowed", "utilization": 0.2}
    observed.observe(info)
    observed.observe({**info, "utilization": utilization})
    service = ProviderUsageService(usage_runtime("claude-agent"), claude_usage=observed.observation)
    try:
        assert (await service.report()).providers == []
    finally:
        await service.aclose()
