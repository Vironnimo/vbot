"""Providers: context-window resolution, Context capacity and the per-request output limit."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from core.providers.providers import (
    GLOBAL_CONTEXT_WINDOW_FLOOR,
    LOCAL_CONTEXT_DEFAULT_CAP,
    REQUEST_OUTPUT_ALLOWANCE_CAP,
    ProviderConfig,
    RequestInput,
    context_capacity,
    model_is_local,
    resolve_context_window,
    resolve_effective_context_window,
    resolve_request_output_limit,
)
from core.utils.errors import ProviderError


def _provider(context_window: int | None) -> ProviderConfig:
    return ProviderConfig(
        id="p",
        name="P",
        adapter="openai_compatible",
        base_url="https://example.test/v1",
        context_window=context_window,
    )


@pytest.mark.parametrize(
    ("model_window", "provider", "expected"),
    [
        pytest.param(262_144, _provider(50_000), 262_144, id="model-window-wins"),
        pytest.param(None, _provider(50_000), 50_000, id="provider-default"),
        pytest.param(None, _provider(None), GLOBAL_CONTEXT_WINDOW_FLOOR, id="floor"),
        pytest.param(None, None, GLOBAL_CONTEXT_WINDOW_FLOOR, id="floor-without-provider"),
        # A stray 0 from an old catalog must never reach a caller as a budget.
        pytest.param(0, _provider(50_000), 50_000, id="zero-model-window-is-unknown"),
    ],
)
def test_resolve_context_window_chain(
    model_window: int | None, provider: ProviderConfig | None, expected: int
) -> None:
    resolved = resolve_context_window(model_window, provider)

    assert resolved == expected
    assert resolved > 0


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param({"ollama": {"local": True}}, True, id="local-flag-in-any-provider-blob"),
        pytest.param({"ollama": {"remote": True}}, False, id="remote-flag"),
        pytest.param(None, False, id="no-metadata"),
        pytest.param({"ollama": "local"}, False, id="non-mapping-blob"),
    ],
)
def test_model_is_local(metadata: dict[str, Any] | None, expected: bool) -> None:
    assert model_is_local(metadata) is expected


_LOCAL = {"ollama": {"local": True}}


@pytest.mark.parametrize(
    ("model_window", "metadata", "local_context_windows", "expected"),
    [
        # Remote Models trust the reported window: no cap, no setting.
        pytest.param(262_144, {"ollama": {"remote": True}}, None, 262_144, id="remote"),
        pytest.param(262_144, _LOCAL, None, LOCAL_CONTEXT_DEFAULT_CAP, id="local-capped"),
        pytest.param(8192, _LOCAL, None, 8192, id="local-below-cap"),
        pytest.param(
            None,
            _LOCAL,
            None,
            min(LOCAL_CONTEXT_DEFAULT_CAP, GLOBAL_CONTEXT_WINDOW_FLOOR),
            id="local-unknown-window-caps-the-chain",
        ),
        pytest.param(262_144, _LOCAL, {"ollama/m": 16_384}, 16_384, id="setting-wins"),
        # The setting is a user decision; it is not clamped to the default cap.
        pytest.param(262_144, _LOCAL, {"ollama/m": 65_536}, 65_536, id="setting-exceeds-cap"),
        pytest.param(
            262_144,
            _LOCAL,
            {"ollama/other": 65_536},
            LOCAL_CONTEXT_DEFAULT_CAP,
            id="setting-for-other-model",
        ),
        pytest.param(
            262_144, _LOCAL, {"ollama/m": 0}, LOCAL_CONTEXT_DEFAULT_CAP, id="non-positive-setting"
        ),
        pytest.param(
            262_144, _LOCAL, {"ollama/m": "16384"}, LOCAL_CONTEXT_DEFAULT_CAP, id="non-int-setting"
        ),
        pytest.param(
            262_144, _LOCAL, {"ollama/m": True}, LOCAL_CONTEXT_DEFAULT_CAP, id="boolean-setting"
        ),
    ],
)
def test_resolve_effective_context_window(
    model_window: int | None,
    metadata: dict[str, Any],
    local_context_windows: dict[str, Any] | None,
    expected: int,
) -> None:
    def read_local_windows() -> dict[str, Any]:
        assert model_is_local(metadata)
        return local_context_windows or {}

    resolved = resolve_effective_context_window(
        model_window,
        None,
        model_metadata=metadata,
        model_key="ollama/m",
        local_context_windows=local_context_windows
        if local_context_windows is not None
        else read_local_windows,
    )

    assert resolved == expected


@pytest.mark.parametrize(
    ("limits", "window", "request_input", "expected"),
    [
        pytest.param(
            (500, 8_000, 4_096), 10_000, RequestInput.estimate(1_000), 500, id="explicit-fits"
        ),
        pytest.param(
            (None, 10_000, 4_096),
            10_000,
            RequestInput.estimate(1_000),
            10_000 - 1_000 - 256,
            id="model-limit-clamped-to-remaining-context-minus-margin",
        ),
        # No ceiling means no wire max_tokens, but the capacity checks still run.
        pytest.param(
            (None, None, None), 10_000, RequestInput.estimate(1_000), None, id="no-ceiling-fits"
        ),
        # A measured value is used as reported: no estimation margin.
        pytest.param(
            (None, 64_000, None),
            200_000,
            RequestInput.measured(150_000),
            50_000,
            id="measured-input-carries-no-margin",
        ),
        pytest.param(
            (None, 64_000, None),
            200_000,
            RequestInput.measured(150_000, estimated_change=2_000),
            50_000 - 500,
            id="only-the-estimated-change-carries-the-margin",
        ),
        pytest.param(
            (None, 64_000, None),
            200_000,
            RequestInput.measured(150_000, estimated_change=-2_000),
            50_000 - 500,
            id="a-shrinking-change-carries-the-margin-too",
        ),
        pytest.param(
            (None, 128_000, None),
            200_000,
            RequestInput.estimate(100_000),
            100_000 - 25_000,
            id="an-estimated-input-carries-the-margin",
        ),
        # Live Luna hit estimated 218470 / 272000: the 25% margin (54618) must
        # not abort a request with 53530 tokens of room; it takes half of it.
        pytest.param(
            (None, 272_000, 8_192),
            272_000,
            RequestInput.estimate(218_470),
            (272_000 - 218_470) // 2,
            id="margin-takes-at-most-half-the-room",
        ),
    ],
)
def test_resolve_request_output_limit(
    limits: tuple[int | None, int | None, int | None],
    window: int,
    request_input: RequestInput,
    expected: int | None,
) -> None:
    explicit_limit, model_output_limit, provider_default = limits

    resolved = resolve_request_output_limit(
        explicit_limit=explicit_limit,
        model_output_limit=model_output_limit,
        provider_default=provider_default,
        effective_context_window=window,
        request_input=request_input,
    )

    assert resolved == expected


@pytest.mark.parametrize(
    ("explicit_limit", "curated", "floor", "expected"),
    [
        pytest.param(None, None, 0, REQUEST_OUTPUT_ALLOWANCE_CAP, id="ceiling-capped"),
        pytest.param(500_000, None, 0, 500_000, id="explicit-limit-stays"),
        pytest.param(None, None, 300_000, 300_000, id="thinking-floor-stays"),
        pytest.param(None, 393_216, 0, 393_216, id="curated-above-cap"),
        pytest.param(None, 32_000, 0, 32_000, id="curated-below-cap"),
        pytest.param(None, 943_719, 0, 943_718, id="curated-within-ceiling"),
        pytest.param(900, 393_216, 0, 900, id="explicit-limit-over-curated"),
    ],
)
def test_output_allowance_cap_bounds_only_what_vbot_chose(
    explicit_limit: int | None, curated: int | None, floor: int, expected: int
) -> None:
    resolved = resolve_request_output_limit(
        explicit_limit=explicit_limit,
        output_limit_default=curated,
        model_output_limit=943_718,
        provider_default=None,
        effective_context_window=1_048_576,
        request_input=RequestInput.measured(100_000),
        minimum_output_tokens=floor,
    )

    assert resolved == expected


@pytest.mark.parametrize(
    "request_input",
    [RequestInput.estimate, RequestInput.measured],
    ids=["estimated", "measured"],
)
def test_output_allowance_shrinks_steadily_until_the_window_is_full(
    request_input: Callable[[int], RequestInput],
) -> None:
    """A growing input never earns a larger allowance, up to the last free token."""

    # This window crosses the Model ceiling, the 256-token minimum margin,
    # the 25% estimate margin and the half-room cap even at single-token steps.
    window = 2_400
    ceiling = 1_200
    previous = ceiling
    for tokens in range(window):
        allowance = resolve_request_output_limit(
            explicit_limit=None,
            model_output_limit=ceiling,
            provider_default=None,
            effective_context_window=window,
            request_input=request_input(tokens),
        )
        assert allowance is not None and 1 <= allowance <= previous, tokens
        previous = allowance
    assert previous == 1


@pytest.mark.parametrize(
    ("limits", "request_input", "input_limit"),
    [
        # An estimate that fills the window is no longer sent unclamped.
        pytest.param((None, 8_192, None), RequestInput.estimate(10_000), None, id="window-full"),
        pytest.param((None, None, None), RequestInput.measured(20_000), None, id="no-ceiling"),
        pytest.param(
            (None, 8_192, None), RequestInput.measured(8_001), 8_000, id="above-input-limit"
        ),
    ],
)
def test_request_input_that_does_not_fit_fails_locally(
    limits: tuple[int | None, int | None, int | None],
    request_input: RequestInput,
    input_limit: int | None,
) -> None:
    """Input beyond the window or a reported input limit fails before I/O, asking for Compaction."""

    explicit_limit, model_output_limit, provider_default = limits
    with pytest.raises(ProviderError, match="compact the Context") as exc_info:
        resolve_request_output_limit(
            explicit_limit=explicit_limit,
            model_output_limit=model_output_limit,
            provider_default=provider_default,
            effective_context_window=10_000,
            request_input=request_input,
            input_limit=input_limit,
        )

    assert exc_info.value.retryable is False


def test_input_at_the_input_limit_still_fits() -> None:
    assert (
        resolve_request_output_limit(
            explicit_limit=None,
            model_output_limit=32_000,
            provider_default=None,
            effective_context_window=200_000,
            request_input=RequestInput.measured(128_000),
            input_limit=128_000,
        )
        == 32_000
    )


@pytest.mark.parametrize(
    ("window", "input_limit", "expected"),
    [
        pytest.param(200_000, 128_000, 128_000, id="input-limit-below-window"),
        pytest.param(200_000, None, 200_000, id="no-input-limit"),
        pytest.param(100_000, 128_000, 100_000, id="input-limit-above-window"),
    ],
)
def test_context_capacity(window: int, input_limit: int | None, expected: int) -> None:
    assert context_capacity(window, input_limit) == expected
