"""Tests for the ``vbot task-model`` commands: bindings, options, RPC requests and output."""

from __future__ import annotations

import io
import json
import sys
from typing import Any

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli

TTS_TARGET = "openrouter/microsoft/mai-voice-2::api-key"


def test_local_task_model_setup_reports_the_reached_state(rpc: FakeRpc, run_cli: RunCli) -> None:
    target = "local/granite-embedding-r2"
    for action, state in (("status", "missing"), ("install", "installing"), ("cancel", "missing")):
        method = f"task_model.local_setup_{action}"
        rpc.reply(
            method,
            {
                "state": state,
                "phase": "checking",
                "error": "",
                "progress": {"completed": 4, "total": 20},
            },
        )
        code, out, _err = run_cli("task-model", "local", action, target)
        assert code == 0 and target in out and state in out
        assert rpc.calls[-1] == (method, {"target": target})
        if action == "install":
            assert (
                f"vbot task-model local status {target}" in out
                and "--port" in out
                and "4 of 20 bytes" in out
            )


@pytest.mark.parametrize(
    ("loaded", "busy", "released"),
    [
        (False, True, False),  # Still loading for the first time.
        (True, True, False),
        (False, False, True),
        (False, False, False),
    ],
)
def test_local_task_model_unload_distinguishes_busy_from_released(
    rpc: FakeRpc, run_cli: RunCli, loaded: bool, busy: bool, released: bool
) -> None:
    target = "local/parakeet"
    method = "task_model.local_unload"
    row = {"target": target, "loaded": loaded, "busy": busy}
    rpc.reply("task_model.local_memory_status", {"models": [row]})
    rpc.reply(method, {"models": [row], "released": released})
    assert target in run_cli("task-model", "local", "memory")[1]
    args = ("task-model", "local", "unload", target)
    code, out, err = run_cli(*args)
    assert code == int(busy) and target in out
    if busy:
        assert "task-model local memory --host" in err
    code, out, _ = run_cli(*args, "--json")
    answer = json.loads(out)
    assert code == int(busy) and answer["ok"] is (not busy)
    assert answer["result"] == {"model": row, "released": released}
    assert rpc.calls[-1] == (method, {"target": target})


def _saved(task_type: str, target: str, options: dict[str, Any]) -> dict[str, Any]:
    return {"model_tasks": {task_type: {"target": target, "options": options}}}


@pytest.mark.parametrize("output", ["human", "plain"])
def test_task_model_list_prints_one_row_per_binding(
    rpc: FakeRpc, run_cli: RunCli, output: str
) -> None:
    rpc.reply(
        "task_model.settings",
        {
            "model_tasks": {
                "text_to_speech": {
                    "target": "openai/gpt-4o-mini-tts::api-key",
                    "options": {"voice": "alloy"},
                    "fallbacks": [
                        {"target": "local/z", "options": {"voice": "cedar"}},
                        {"target": "local/a", "options": {}},
                    ],
                },
                "speech_to_text": {"target": "openai/gpt-4o-transcribe::api-key", "options": {}},
            }
        },
    )

    code, out, _err = run_cli("task-model", "list", "--output", output)

    assert code == 0
    assert rpc.calls == [("task_model.settings", {})]
    assert out.replace("\n  ", " ").splitlines()[1:] == [
        "- speech_to_text: target=openai/gpt-4o-transcribe::api-key options={}",
        '- text_to_speech: target=openai/gpt-4o-mini-tts::api-key options={"voice": "alloy"} '
        'fallback[1].target=local/z fallback[1].options={"voice": "cedar"} '
        "fallback[2].target=local/a fallback[2].options={}",
    ]


def test_task_model_list_reports_the_empty_state(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("task_model.settings", {"model_tasks": {}})

    code, out, _err = run_cli("task-model", "list")

    assert code == 0
    assert out.strip()


def test_task_model_status_reports_configured_and_usable(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "task_model.status", {"task_type": "text_to_speech", "configured": True, "usable": True}
    )

    code, out, _err = run_cli("task-model", "status", "text_to_speech")

    assert code == 0
    assert rpc.calls == [("task_model.status", {"task_type": "text_to_speech"})]
    assert out.splitlines() == ["task-model text_to_speech: configured=yes usable=yes"]


def test_task_model_targets_prints_one_row_per_target(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "task_model.list_targets",
        {
            "targets": [
                {
                    "id": "openai/gpt-4o-transcribe::api-key",
                    "kind": "provider",
                    "label": "OpenAI · GPT-4o Transcribe",
                    "usable": True,
                }
            ]
        },
    )

    code, out, _err = run_cli("task-model", "targets", "speech_to_text")

    assert code == 0
    assert rpc.calls == [("task_model.list_targets", {"task_type": "speech_to_text"})]
    assert out.splitlines()[1:] == [
        "- id=openai/gpt-4o-transcribe::api-key kind=provider "
        "label=OpenAI · GPT-4o Transcribe usable=yes"
    ]


def test_task_model_commands_reject_an_unknown_task_type(rpc: FakeRpc, run_cli: RunCli) -> None:
    with pytest.raises(SystemExit) as exc_info:
        run_cli("task-model", "targets", "audio_effect_generation")

    assert exc_info.value.code == 2
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("target", "params"),
    [
        pytest.param(
            ("openai/tts::api-key",),
            {"task_type": "text_to_speech", "target": "openai/tts::api-key"},
            id="explicit-target",
        ),
        pytest.param((), {"task_type": "text_to_speech"}, id="current-binding"),
    ],
)
def test_task_model_options_prints_the_option_schema(
    rpc: FakeRpc, run_cli: RunCli, target: tuple[str, ...], params: dict[str, str]
) -> None:
    schema: dict[str, Any] = {
        "configured_options": {"voice": "Harper"},
        "fields": [{"name": "voice", "label": "Voice"}, {"name": "volume", "label": "Volume"}],
    }
    rpc.reply("task_model.options", {"schema": schema})

    code, out, _err = run_cli("task-model", "options", "text_to_speech", *target)

    assert code == 0
    assert rpc.calls == [("task_model.options", params)]
    assert json.loads(out) == schema
    code, out, _ = run_cli(
        "task-model", "option", "list", "text_to_speech", *target, "--limit", "1"
    )
    page = json.loads(out)
    assert code == 0 and page["configured_options"] == schema["configured_options"]
    assert page["fields"] == schema["fields"][:1]
    code, out, _ = run_cli(
        "task-model",
        "option",
        "list",
        "text_to_speech",
        *target,
        "--cursor",
        page["page"]["next_cursor"],
    )
    assert code == 0 and json.loads(out)["fields"] == schema["fields"][1:]


# The declared field types decide how ``--option`` text is read: a choice of digits stays text.
_OPTION_SCHEMA = {
    "schema": {
        "fields": [
            {"name": "voice", "type": "select"},
            {"name": "speed", "type": "number"},
            {"name": "style", "type": "select"},
            {"name": "normalize", "type": "boolean"},
        ]
    }
}


@pytest.mark.parametrize(
    ("options", "stdin", "saved_options"),
    [
        pytest.param(("--options", '{"dimensions": 512}'), None, {"dimensions": 512}, id="json"),
        pytest.param(
            (
                *("--option", "voice", "Harper", "--option", "speed", "1.25"),
                *("--option", "style", "2", "--option", "normalize", "off"),
                *("--option", "unlisted", "3"),
            ),
            None,
            {"voice": "Harper", "speed": 1.25, "style": "2", "normalize": False, "unlisted": 3},
            id="typed-pairs",
        ),
        pytest.param(("--options-stdin",), '{"voice":"Harper"}\n', {"voice": "Harper"}, id="stdin"),
    ],
)
def test_task_model_set_replaces_the_binding_with_the_given_options(
    rpc: FakeRpc,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    options: tuple[str, ...],
    stdin: str | None,
    saved_options: dict[str, Any],
) -> None:
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    rpc.reply("task_model.options", _OPTION_SCHEMA)
    rpc.reply("task_model.update", _saved("text_to_speech", TTS_TARGET, saved_options))

    code, out, _err = run_cli("task-model", "set", "text_to_speech", TTS_TARGET, *options)

    assert code == 0
    schema_calls = [("task_model.options", {"task_type": "text_to_speech", "target": TTS_TARGET})]
    assert rpc.calls == [
        *(schema_calls if "--option" in options else []),
        (
            "task_model.update",
            {"model_tasks": {"text_to_speech": {"target": TTS_TARGET, "options": saved_options}}},
        ),
    ]
    assert out.splitlines() == [
        f"text_to_speech: target={TTS_TARGET} options={json.dumps(saved_options, sort_keys=True)}"
    ]


@pytest.mark.parametrize("options_json", ["{not json", '["a"]'])
def test_task_model_set_rejects_options_that_are_not_a_json_object(
    rpc: FakeRpc, run_cli: RunCli, options_json: str
) -> None:
    code, out, _err = run_cli(
        "task-model", "set", "text_embedding", "local/whisper", "--options", options_json
    )

    assert code == 2
    assert "--options" in out
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("args", "stdin"),
    [
        (("set", TTS_TARGET, "--options", '{"voice":"Harper","voice":"Klaus"}'), None),
        (("set", TTS_TARGET, "--options-stdin"), r'{"voice":"Klaus","vo\u0069ce":"Harper"}'),
        (("set", TTS_TARGET, "--option", "voice", "Harper", "--option", "voice", "Klaus"), None),
        (("set-option", "extra_options", '{"voice":1,"voice":2}'), None),
    ],
)
def test_task_model_duplicate_options_never_reach_a_write(
    rpc: FakeRpc,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    stdin: str | None,
) -> None:
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    rpc.reply("task_model.options", _OPTION_SCHEMA)
    code, out, _err = run_cli("task-model", args[0], "text_to_speech", *args[1:])
    assert code == 2 and "voice" in out
    assert all(method == "task_model.options" for method, _ in rpc.calls)


@pytest.mark.parametrize("error", ["option", "target", "schema"])
def test_task_model_set_recovery_preserves_the_requested_target(
    rpc: FakeRpc, run_cli: RunCli, error: str
) -> None:
    if error != "schema":
        rpc.fail(
            "task_model.update",
            "invalid_request",
            "rejected",
            data={"reason": "invalid_target"} if error == "target" else {},
        )
        args: tuple[str, ...] = ("--options", '{"voice":"invalid"}')
    else:
        rpc.fail("task_model.options", "invalid_request", "unknown target")
        args = ("--option", "voice", "invalid")
    code, _, err = run_cli("task-model", "set", "text_to_speech", TTS_TARGET, *args)
    assert code == 1 and "--port 8420" in err
    if error == "option":
        assert f"task-model option list text_to_speech {TTS_TARGET}" in err
    else:
        assert "task-model target list text_to_speech" in err
        assert "task-model option list" not in err


def test_task_model_set_refuses_a_blank_target_before_reading_options(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    code, out, _ = run_cli("task-model", "set", "text_to_speech", " ", "--options-stdin")
    assert code == 2 and not rpc.calls
    assert "task-model target list text_to_speech" in out and "--port 8420" in out


def test_task_model_clear_saves_an_empty_target(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("task_model.update", {"model_tasks": {}})

    code, out, _err = run_cli("task-model", "clear", "image_generation")

    assert code == 0
    assert rpc.calls == [
        ("task_model.update", {"model_tasks": {"image_generation": {"target": ""}}})
    ]
    assert "image_generation" in out


@pytest.mark.parametrize(
    ("argv", "stdin", "patch", "saved_options"),
    [
        pytest.param(
            ("set-option", "text_to_speech", "speed", "1.25"),
            None,
            {"set": {"speed": 1.25}},
            {"voice": "Harper", "speed": 1.25},
            id="set-typed-value",
        ),
        pytest.param(
            ("set-option", "text_to_speech", "style", "2"),
            None,
            {"set": {"style": "2"}},
            {"style": "2"},
            id="set-digit-choice",
        ),
        pytest.param(
            ("set-option", "text_to_speech", "extra_options", "--stdin"),
            '{"style":"friendly"}\n',
            {"set": {"extra_options": {"style": "friendly"}}},
            {"extra_options": {"style": "friendly"}},
            id="set-json-from-stdin",
        ),
        pytest.param(
            ("unset-option", "text_to_speech", "speed"),
            None,
            {"unset": ["speed"]},
            {"voice": "Harper"},
            id="unset",
        ),
    ],
)
def test_task_model_option_commands_patch_one_option_and_print_the_saved_binding(
    rpc: FakeRpc,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    argv: tuple[str, ...],
    stdin: str | None,
    patch: dict[str, Any],
    saved_options: dict[str, Any],
) -> None:
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    rpc.reply("task_model.options", _OPTION_SCHEMA)
    rpc.reply("task_model.patch_options", _saved("text_to_speech", TTS_TARGET, saved_options))

    code, out, _err = run_cli("task-model", *argv)

    assert code == 0
    schema_calls = [("task_model.options", {"task_type": "text_to_speech"})]
    assert rpc.calls == [
        *(schema_calls if argv[0] == "set-option" else []),
        ("task_model.patch_options", {"task_type": "text_to_speech", **patch}),
    ]
    assert out.rstrip().endswith(f"options={json.dumps(saved_options, sort_keys=True)}")


@pytest.mark.parametrize(
    "argv",
    [
        ("set", "text_to_speech", TTS_TARGET, "--option", "style", "2"),
        ("set-option", "text_to_speech", "style", "2"),
    ],
)
@pytest.mark.parametrize("failure", ["rpc-error", "missing-schema"])
def test_task_model_option_changes_require_the_declared_types(
    rpc: FakeRpc, run_cli: RunCli, argv: tuple[str, ...], failure: str
) -> None:
    if failure == "rpc-error":
        rpc.fail("task_model.options", "schema_unavailable", "Option types are unavailable")
    else:
        rpc.reply("task_model.options", {})

    code, out, _err = run_cli("task-model", *argv)

    assert code == 1
    assert rpc.methods == ["task_model.options"]
    if failure == "rpc-error":
        assert "schema_unavailable" in out
