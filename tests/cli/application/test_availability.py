"""The update check says whether the channel publishes a newer version, and keeps the answer."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from cli.application import availability
from cli.application.state import (
    CHANNEL_DOWNLOADS,
    CHANNEL_URLS,
    RELEASE_TAG_DOWNLOADS,
    ApplicationError,
    Installation,
)

_START = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)


def _install(root: Path) -> Installation:
    install = Installation(root, "server", "127.0.0.1", 8420, str(root / "data"))
    version = root / "versions" / "rel_active"
    version.mkdir(parents=True)
    (version / "release.json").write_text(
        json.dumps({"version": "0.4.35", "channel": "release"}), encoding="utf-8"
    )
    (root / "active-version").write_text("rel_active\n", encoding="ascii")
    return install


class _Channel:
    """The release channel's identity download; counts how often it is asked."""

    def __init__(self, version_id: str = "rel_newer", version: str = "0.4.36") -> None:
        self.identity = {
            "schema_version": 1,
            "version_id": version_id,
            "version": version,
            "channel": "release",
        }
        self.requests = 0
        self.offline = False

    def client(self) -> httpx.Client:
        def answer(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == f"{CHANNEL_DOWNLOADS['release']}/vbot-release.json"
            self.requests += 1
            if self.offline:
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(200, json=self.identity)

        return httpx.Client(transport=httpx.MockTransport(answer))


@pytest.mark.parametrize(
    ("version_id", "version", "newer"),
    [
        pytest.param("rel_newer", "0.4.36", True, id="newer"),
        pytest.param("rel_active", "0.4.35", False, id="active"),
        pytest.param("rel_older", "0.4.34", False, id="older"),
    ],
)
def test_check_stores_whether_an_update_would_install_a_newer_version(
    tmp_path: Path, version_id: str, version: str, newer: bool
) -> None:
    install = _install(tmp_path)
    channel = _Channel(version_id, version)

    result = availability.check(install, client=channel.client(), now=lambda: _START)

    expected = {"version_id": version_id, "version": version, "label": version} if newer else None
    assert result.projection() == {
        "channel": "release",
        "checked_at": "2026-11-02T08:00:00.000000Z",
        "error": None,
        "notes": None,
        "available": expected,
    }
    # Every reader (tray, server, CLI) sees the stored answer.
    stored = availability.read(install)
    assert stored is not None and stored.projection() == result.projection()


def test_refresh_asks_the_channel_only_when_the_answer_is_due(tmp_path: Path) -> None:
    install = _install(tmp_path)
    channel = _Channel()
    client = channel.client()

    def refresh(after: timedelta) -> availability.Availability:
        return availability.refresh(install, client=client, now=lambda: _START + after)

    refresh(timedelta())
    refresh(timedelta(hours=5))
    assert channel.requests == 1
    refresh(availability.CHECK_INTERVAL)
    assert channel.requests == 2

    # An answer for another active version (an update installed one) is due at once.
    (tmp_path / "active-version").write_text("rel_newer\n", encoding="ascii")
    (tmp_path / "versions" / "rel_newer").mkdir()
    (tmp_path / "versions" / "rel_newer" / "release.json").write_text(
        json.dumps({"version": "0.4.36", "channel": "release"}), encoding="utf-8"
    )
    assert availability.read(install) is None
    assert refresh(availability.CHECK_INTERVAL + timedelta(minutes=1)).available is None
    assert channel.requests == 3


def test_a_failed_check_keeps_the_known_answer_and_is_retried_sooner(tmp_path: Path) -> None:
    install = _install(tmp_path)
    channel = _Channel()
    client = channel.client()
    availability.check(install, client=client, now=lambda: _START)

    channel.offline = True
    failed = availability.refresh(
        install, client=client, now=lambda: _START + availability.CHECK_INTERVAL
    )

    assert failed.error == "offline"
    assert failed.available is not None and failed.available.version_id == "rel_newer"
    assert failed.checked_at == "2026-11-02T08:00:00.000000Z"
    after_failure = _START + availability.CHECK_INTERVAL
    availability.refresh(install, client=client, now=lambda: after_failure + timedelta(minutes=30))
    assert channel.requests == 2
    availability.refresh(install, client=client, now=lambda: after_failure + timedelta(hours=1))
    assert channel.requests == 3


def test_an_unreadable_record_only_makes_the_check_due(tmp_path: Path) -> None:
    install = _install(tmp_path)
    (tmp_path / availability.RECORD_NAME).write_text("{not json", encoding="utf-8")
    channel = _Channel()

    assert availability.read(install) is None
    result = availability.refresh(install, client=channel.client(), now=lambda: _START)

    assert channel.requests == 1 and result.available is not None


@pytest.mark.parametrize(
    "case", ["verified", "wrong-digest", "offline", "oversized", "invalid-date", "main"]
)
def test_offered_update_survives_optional_changelog_failures(tmp_path, case, monkeypatch):
    channel = "main" if case == "main" else "release"
    install = replace(
        _install(tmp_path), release_url=CHANNEL_URLS[channel], release_public_key="configured"
    )
    releases = [
        {
            "version": f"0.4.{patch}",
            "date": "2026-11-20",
            "before_update": None,
            "markdown": "## Fixes\n- Fixed.",
        }
        for patch in [35, 37, 36, 38]
    ]
    if case == "invalid-date":
        releases[1]["date"] = "2026-11-31"
    data = json.dumps({"schema_version": 1, "releases": releases}).encode()
    if case == "oversized":
        data += b" " * (256 * 1024)
    digest = "0" * 64 if case == "wrong-digest" else hashlib.sha256(data).hexdigest()
    identity = {
        **_Channel(version="0.4.37").identity,
        "channel": channel,
        "assets": {"vbot-changelog.json": digest},
    }
    requests = []

    def answer(request):
        requests.append(str(request.url))
        if request.url.path.endswith("/vbot-release.json"):
            return httpx.Response(200, json=identity)
        if case == "offline":
            raise httpx.ConnectError("unavailable")
        return httpx.Response(200, content=data)

    monkeypatch.setattr(availability, "_utc_now", lambda: _START)
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        result = availability.check(install, client=client)
        assert result.available and not result.error
        assert availability.read(install) == result
        assert result.notes_expected is (case != "main")
        assert result.notes == ([releases[1], releases[2]] if case == "verified" else None)
        initial = [f"{CHANNEL_DOWNLOADS[channel]}/vbot-release.json"] + (
            [] if channel == "main" else [f"{install.asset_base('0.4.37')}/vbot-changelog.json"]
        )
        assert requests == initial

        # A regular main update can use the current build, while the tray
        # still binds a click to the offer it displayed.
        if case == "main":
            assert availability.review(install) == ([], None)
            offered = result.available.version_id
            assert availability.review(install, offered=offered) == ([], offered)

        retry_at = _START + availability.RETRY_INTERVAL
        availability.refresh(install, client=client, now=lambda: retry_at - timedelta(seconds=1))
        assert requests == initial
        retried = availability.refresh(install, client=client, now=lambda: retry_at)
    expected_retries = 2 if result.notes_expected and result.notes is None else 1
    assert requests == initial * expected_retries
    assert retried.available == result.available


def test_selected_release_review_reads_the_selected_tag_from_the_main_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = replace(
        _install(tmp_path), release_url=CHANNEL_URLS["main"], release_public_key="configured"
    )
    release = {
        "version": "0.4.36",
        "date": "2026-11-20",
        "before_update": "Update the companion client.",
        "markdown": "## Fixes\n- Fixed.",
    }
    data = json.dumps({"schema_version": 1, "releases": [release]}).encode()
    identity = {
        **_Channel().identity,
        "version_switch_protocol": 1,
        "assets": {"vbot-changelog.json": hashlib.sha256(data).hexdigest()},
    }
    base = f"{RELEASE_TAG_DOWNLOADS}/v0.4.36"
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append(url)
        if url == f"{base}/vbot-release.json":
            return httpx.Response(200, json=identity)
        assert url == f"{base}/vbot-changelog.json"
        return httpx.Response(200, content=data)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(httpx, "Client", lambda **_kwargs: client)

    notes, _ = availability.review(install, selected=release["version"])

    assert notes == [release]
    assert requests == [f"{base}/vbot-release.json", f"{base}/vbot-changelog.json"]


def test_prepared_release_review_checks_the_bound_manifest_and_only_its_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = replace(_install(tmp_path), release_public_key="configured")
    root = install.version("rel_prepared")
    member = "app/changelog/0.4.36.md"
    notice = root / member
    notice.parent.mkdir(parents=True)
    data = b"# v0.4.36 - 2026-11-20\r\n\r\n## Before you update\r\nRestart the client.\r\n"
    notice.write_bytes(data)
    content = json.dumps(
        {
            "version": "0.4.36",
            "channel": "release",
            "files": {member: hashlib.sha256(data).hexdigest(), "app/missing_module.py": "a" * 64},
        }
    ).encode()
    path = root / "release.json"
    path.write_bytes(content)
    manifest_sha256 = hashlib.sha256(content).hexdigest()

    def review(*, required: bool = False):
        return availability.review(
            install,
            prepared="rel_prepared",
            prepared_manifest_sha256=manifest_sha256,
            prepared_notes_expected=required,
        )

    notes, _ = review()
    assert [item["before_update"] for item in notes] == ["Restart the client."]
    path.write_bytes(content + b"\n")
    with pytest.raises(ApplicationError, match="manifest changed"):
        review()
    path.write_bytes(content)
    notice.write_bytes(data.replace(b"Restart", b"Reopen!"))
    with pytest.raises(ApplicationError, match="release notes changed"):
        review()

    # A rebuild of the active version has no applicable notices. The target
    # notice still has to verify when the publisher advertised it.
    active = install.version() / "release.json"
    active.write_text('{"version": "0.4.36"}', encoding="utf-8")
    with pytest.raises(ApplicationError, match="release notes changed"):
        review(required=True)
    notice.write_bytes(data)
    assert review(required=True) == ([], None)

    # Older packages may omit a version label and have no bundled notices.
    content = b'{"channel":"release","files":{"app/cli/main.py":"unused"}}'
    path.write_bytes(content)
    manifest_sha256 = hashlib.sha256(content).hexdigest()
    assert review() == ([], None)

    # For the same offered release, manual preparation must supply advertised notices.
    monkeypatch.setattr(
        availability,
        "_check_channel",
        lambda *_a, **_kw: (
            {
                "version_id": "rel_prepared",
                "version": "0.4.36",
                "assets": {"vbot-changelog.json": "a" * 64},
            },
            None,
        ),
    )
    availability.check(install)
    with pytest.raises(ApplicationError, match="missing its advertised release notes"):
        review()
