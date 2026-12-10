"""channel_send's definition: the per-Agent profile, the fields each platform offers,
exact Channel ids, and how a call is labeled."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.tools.channel import CHANNEL_SEND_TOOL_DESCRIPTION, CHANNEL_SEND_TOOL_NAME
from core.tools.tools import ToolDefinitionProfileContext
from tests.core.tools.channel_send_test_support import (
    channel_send,
    delivered,
    make_channel_config,
    options,
    refused,
)

ALL_FIELDS = {
    "channel_id",
    "message",
    "platform_target",
    "thread_id",
    "file_paths",
}


def test_profile_offers_the_fields_of_the_agents_platforms_without_naming_channels(
    tmp_path: Path,
) -> None:
    # The System Prompt lists the Agent's Channels; the definition stays the same
    # while they change on the same platforms.
    tool = channel_send(
        tmp_path,
        make_channel_config(channel_id="sl-main"),
        make_channel_config(channel_id="dc-team", platform="discord"),
        make_channel_config(channel_id="sl-disabled", enabled=False),
        make_channel_config(channel_id="sl-other", agent_id="agent-2"),
    )

    definition = tool.definition()
    tool.service.list_channels.return_value += [
        make_channel_config(channel_id="mail-main", platform="email"),
        make_channel_config(channel_id="tg-main", platform="telegram"),
    ]

    assert definition is not None
    assert definition == tool.definition()
    assert definition["description"] == CHANNEL_SEND_TOOL_DESCRIPTION
    assert "sl-main" not in str(definition) and "dc-team" not in str(definition)
    parameters = definition["parameters"]
    # One Channel is enough to know where to send; the Tool asks when there are several.
    assert set(parameters) == {"type", "properties"}
    assert "additionalProperties" not in str(parameters)
    properties = parameters["properties"]
    assert set(properties) == ALL_FIELDS
    assert "enum" not in properties["channel_id"]


@pytest.mark.parametrize(
    ("platform", "fields"),
    [
        ("discord", {"channel_id", "message", "platform_target", "file_paths"}),
        ("slack", {"channel_id", "message", "platform_target", "thread_id", "file_paths"}),
        ("mattermost", {"channel_id", "message", "platform_target", "thread_id", "file_paths"}),
        ("whatsapp", {"channel_id", "message", "platform_target", "file_paths"}),
    ],
)
def test_each_platform_offers_the_fields_it_delivers(
    tmp_path: Path, platform: str, fields: set[str]
) -> None:
    tool = channel_send(
        tmp_path,
        make_channel_config(channel_id="work", platform=platform, allowed_chat_ids=["C1"]),
    )

    definition = tool.definition()
    envelope = tool.call({"message": "    Done\n"})

    assert definition is not None
    assert set(definition["parameters"]["properties"]) == fields
    delivered(envelope)
    assert tool.sent() == [("work", "    Done\n", "C1", options(expected_platform=platform))]


def test_profile_hides_the_tool_without_an_enabled_owned_messenger_channel(tmp_path: Path) -> None:
    tool = channel_send(
        tmp_path,
        make_channel_config(channel_id="sl-disabled", enabled=False),
        make_channel_config(channel_id="sl-other", agent_id="agent-2"),
        make_channel_config(channel_id="mail-main", platform="email"),
        make_channel_config(channel_id="tg-main", platform="telegram"),
    )
    profile_context = ToolDefinitionProfileContext(agent_id="agent-1")

    assert (
        tool.registry.provider_definitions(
            [CHANNEL_SEND_TOOL_NAME], profile_context=profile_context
        )
        == []
    )
    assert (
        tool.registry.prompt_definitions([CHANNEL_SEND_TOOL_NAME], profile_context=profile_context)
        == []
    )
    assert delivered(tool.call({"action": "list"})) == {"channels": 0}


@pytest.mark.parametrize("requested", ["SL-TEAM-A", "sl_team_a", "slak"])
def test_channel_ids_are_never_matched_loosely(tmp_path: Path, requested: str) -> None:
    tool = channel_send(tmp_path, make_channel_config(channel_id="sl-team-a"))

    envelope = tool.call({"channel_id": requested, "message": "Hi", "platform_target": "123"})

    assert refused(envelope) == (
        f'channel_send was not run: you have no Channel "{requested}"; your Channels are '
        'sl-team-a (Slack): {"channel_id":"sl-team-a","platform_target":"123","message":"Hi"}'
    )
    assert tool.sent() == []


@pytest.mark.parametrize(
    ("arguments", "labels"),
    [
        ({"channel": "slack", "text": "Hello there"}, ["slack", "Hello there"]),
        # A call the Tool refuses is labeled as the Model wrote it.
        ({"action": "delete", "message": "Hi"}, ["Hi"]),
        (
            {"channel_id": "sl-main", "file_paths": ["docs/a.pdf", "C:/my docs/b.png"]},
            ["sl-main", "a.pdf", "b.png"],
        ),
        ({"message": "MEDIA:docs/a.pdf"}, ["a.pdf"]),
    ],
    ids=["other-spellings", "refused-call", "files", "media-marker"],
)
def test_display_labels_what_the_call_meant(
    tmp_path: Path, arguments: dict[str, Any], labels: list[str]
) -> None:
    builder = channel_send(tmp_path).registry.get(CHANNEL_SEND_TOOL_NAME).display.parts_builder
    assert builder is not None

    assert [part.value for part in builder(arguments)] == labels
