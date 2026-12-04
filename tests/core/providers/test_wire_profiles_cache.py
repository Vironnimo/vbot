"""Retention and concurrent publication of resolved wire profiles."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

import pytest

from core.models.models import Capabilities, Model, ReasoningCapabilities
from core.providers import wire_profiles
from core.providers._wire_profile_files import parse_wire_profile_file
from core.providers.wire_observations import WireObservations


def _model(model_id: str) -> Model:
    return Model(
        model_id=model_id,
        name=model_id,
        capabilities=Capabilities(
            vision=False, tools=True, json_mode=False, reasoning=ReasoningCapabilities(False)
        ),
        context_window=None,
        max_output_tokens=None,
    )


@pytest.mark.parametrize("change", ["facts", "files", "store"])
def test_in_flight_resolution_cannot_replace_the_new_profile(
    change: Literal["facts", "files", "store"],
) -> None:
    # An unsupported protocol causes the old resolution to call the reporter
    # after capturing its inputs. Resume it after publishing the newer result.
    entered = threading.Event()
    release = threading.Event()
    main_thread = threading.get_ident()

    def report(_issue: str) -> None:
        if threading.get_ident() != main_thread:
            entered.set()
            assert release.wait(2)

    provider_id = "acme"
    target = (provider_id, "api-key", "m")
    file = parse_wire_profile_file(
        provider_id,
        {"format_version": 1, "defaults": {"protocol": "messages"}},
        source="acme.json",
        report=lambda issue: pytest.fail(issue),
    )
    assert file is not None
    store = WireObservations(None)
    model = _model(target[2])
    profiles = wire_profiles.WireProfiles(
        files={provider_id: file},
        protocol_support=lambda _provider: ("chat_completions",),
        model_resolver=lambda _provider, _model_id: model,
        report=report,
        observations=store,
    )

    with ThreadPoolExecutor(max_workers=1) as worker:
        resolving = worker.submit(profiles.resolve, *target)
        try:
            assert entered.wait(1)
            if change == "files":
                updated_file = parse_wire_profile_file(
                    provider_id,
                    {"format_version": 1, "defaults": {"request": {"output_limit_cap": 47}}},
                    source="acme.json",
                    report=lambda issue: pytest.fail(issue),
                )
                assert updated_file is not None
                profiles.replace_files({provider_id: updated_file})
            else:
                updated_store = WireObservations(None) if change == "store" else store
                updated_store.record_max_output_tokens(*target, 47)
                if change == "store":
                    profiles.set_observations(updated_store)
            current = profiles.resolve(*target)
        finally:
            release.set()
        assert resolving.result(timeout=1).request.output_limit_cap is None

    assert current.request.output_limit_cap == 47
    assert profiles.resolve(*target) is current


def test_unlisted_profiles_use_a_bounded_cache_alongside_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wire_profiles, "_MAX_UNLISTED_PROFILES", 2)
    models = {model_id: _model(model_id) for model_id in ("m1", "m2", "m3")}
    profiles = wire_profiles.WireProfiles(
        files={},
        protocol_support=lambda _provider: ("chat_completions",),
        model_resolver=lambda _provider, model_id: models.get(model_id),
        report=lambda issue: pytest.fail(issue),
    )
    binding = profiles.bind("acme", "api-key")
    catalog = {model_id: binding.profile(model_id) for model_id in models}
    retained = binding.profile("frequent")
    evicted = binding.profile("once")
    assert binding.profile("frequent::pinned") is retained
    binding.profile("new")
    assert binding.profile("frequent") is retained
    assert binding.profile("once") is not evicted
    assert all(binding.profile(model_id) is profile for model_id, profile in catalog.items())
