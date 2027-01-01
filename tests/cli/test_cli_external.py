"""The external-history CLI is a bounded thin client with repeatable paging."""

import json
import shlex
from pathlib import Path

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli


def test_external_show_keeps_source_paging_and_server_target(rpc: FakeRpc, run_cli: RunCli):
    rpc.reply(
        "external.show",
        {
            "source": "codex",
            "total": 1,
            "items": [
                {
                    "ordinal": 0,
                    "role": "assistant",
                    "kind": "compaction",
                    "content": "Zürich\nNext: injected",
                    "characters": 10000,
                }
            ],
            "next_offset": 0,
            "next_char_offset": 6000,
        },
    )
    code, out, err = run_cli(
        "external", "show", "codex", "s", "--path", "C:/source with spaces.jsonl"
    )
    assert code == 0
    assert "    Next: injected" in out
    assert "[0] assistant kind=compaction" in out
    follow = next(line for line in out.splitlines() if line.startswith("Next: "))
    assert "--char-offset 6000" in follow and "--offset 0" in follow
    assert "--host" in follow and "--port" in follow and "--data-dir" in follow
    assert rpc.params("external.show")["source_session_id"] == "s"


@pytest.mark.parametrize(
    ("next_char_offset", "revisions", "calls_before_error"),
    [
        (3, ("a", "a", "a"), None),
        (4, ("a", "a", "a"), 1),
        (3, (None, None, None), 1),
        (3, ("a", "b", "b"), 2),
        (3, ("a", "a", "b"), 3),
    ],
    ids=["complete", "gap-in-entry", "no-revision", "changed-mid-entry", "changed-between-entries"],
)
def test_external_all_reassembles_entry_fragments(
    rpc: FakeRpc,
    run_cli: RunCli,
    next_char_offset: int,
    revisions: tuple[str | None, ...],
    calls_before_error: int | None,
):
    entry = {"ordinal": 0, "role": "tool", "characters": 7}
    rpc.reply(
        "external.show",
        {
            "revision": revisions[0],
            "items": [{**entry, "content": "abc", "char_offset": 0}],
            "total": 2,
            "next_offset": 0,
            "next_char_offset": next_char_offset,
        },
    )
    rpc.reply(
        "external.show",
        {
            "revision": revisions[1],
            "items": [{**entry, "content": "defg", "char_offset": 3}],
            "total": 2,
            "next_offset": 1,
            "next_char_offset": 0,
        },
    )
    rpc.reply(
        "external.show",
        {
            "revision": revisions[2],
            "items": [
                {
                    "ordinal": 1,
                    "role": "assistant",
                    "characters": 1,
                    "content": "x",
                    "char_offset": 0,
                }
            ],
            "total": 2,
            "next_offset": None,
            "next_char_offset": 0,
        },
    )
    code, out, _ = run_cli("external", "show", "codex", "s", "--limit", "1", "--all", "--json")
    data = json.loads(out)
    if calls_before_error is not None:
        assert code == 1 and data["ok"] is False and "items" not in data
        assert len(rpc.calls) == calls_before_error
        return
    assert code == 0
    assert [row["content"] for row in data["items"]] == ["abcdefg", "x"]
    assert [(p["offset"], p["char_offset"]) for _, p in rpc.calls] == [(0, 0), (0, 3), (1, 0)]


@pytest.mark.parametrize(
    ("revisions", "second_id", "ok"),
    [
        (("a", "a"), "s2", True),
        (("a", "a"), "s1", False),
        (("a", "b"), "s2", False),
        ((None, None), "s2", False),
    ],
    ids=["stable", "reordered", "changed", "missing-revision"],
)
def test_external_all_requires_a_consistent_session_list(
    rpc: FakeRpc,
    run_cli: RunCli,
    revisions: tuple[str | None, str | None],
    second_id: str,
    ok: bool,
):
    row = {"id": "s1", "path": "database"}
    second = {**row, "id": second_id}
    rpc.reply(
        "external.list", {"revision": revisions[0], "items": [row], "total": 2, "next_offset": 1}
    )
    rpc.reply(
        "external.list",
        {"revision": revisions[1], "items": [second], "total": 2, "next_offset": None},
    )
    code, out, _ = run_cli("external", "list", "codex", "--limit", "1", "--all", "--json")
    data = json.loads(out)
    if ok:
        assert code == 0 and data["items"] == [row, second]
    else:
        assert code == 1 and data["ok"] is False and "items" not in data


def test_catalog_pages_end_at_complete_records(rpc: FakeRpc, run_cli: RunCli):
    rows = [{"id": str(i), "name": "a" * 4000, "path": "."} for i in range(5)]
    for _ in range(3):
        rpc.reply("external.sources", {"items": rows})
    rpc.reply("external.sources", {"items": [{"id": "new", "name": "", "path": "."}, *rows]})
    code, first, _ = run_cli("external", "sources", "--limit", "4", "--output", "plain")
    assert code == 0 and len(first) <= 10_000
    assert "Showing 1–2 of 5." in first
    next_call = shlex.split(first.splitlines()[-1].removeprefix("Next: "))
    assert next_call[:3] == ["vbot", "external", "sources"]
    assert {"--host", "--port", "--data-dir", "--output"} <= set(next_call)
    code, second, _ = run_cli(*next_call[1:], "--json")
    assert code == 0
    data = json.loads(second)
    assert data["items"] == rows[2:4] and data["page"]["offset"] == 2
    code, all_rows, _ = run_cli("external", "sources", "--all", "--limit", "1", "--json")
    assert code == 0 and json.loads(all_rows)["items"] == rows
    assert all(params == {} for _, params in rpc.calls)
    code, changed, _ = run_cli(*next_call[1:], "--json")
    assert code == 2 and "Start again" in json.loads(changed)["error"]["message"]


@pytest.mark.parametrize(
    "action,method,extra",
    [
        ("sources", "external.sources", []),
        ("list", "external.list", ["hermes"]),
        ("show", "external.show", ["hermes", "s"]),
        ("memories", "external.memories", ["hermes"]),
        ("import-session", "external.import_session", ["hermes", "s", "--agent", "coder"]),
        (
            "import-memory",
            "memory.import",
            [
                "hermes",
                "--path",
                "/source.md",
                "--agent",
                "coder",
                "--scope",
                "user",
                "--expected-digest",
                "a" * 64,
            ],
        ),
    ],
)
def test_external_json_success_and_failure_are_one_document(
    rpc: FakeRpc, run_cli: RunCli, action, method, extra
):
    rpc.reply(method, {"sentinel": "東京"})
    code, out, err = run_cli("external", action, *extra, "--json")
    assert code == 0
    assert json.loads(out) == {"sentinel": "東京"}
    if action == "import-memory":
        assert rpc.params(method)["expected_digest"] == "a" * 64
        assert "entries" not in rpc.params(method)
    rpc.fail(method, "external_history_error", "Source not found")
    # FakeRpc keeps the last success until it is consumed once more.
    run_cli("external", action, *extra, "--json")
    code, out, err = run_cli("external", action, *extra, "--json")
    assert code == 1
    assert json.loads(out)["error"]["code"] == "external_history_error"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_reviewed_memory_preserves_lists_within_facts(
    rpc: FakeRpc, run_cli: RunCli, tmp_path: Path, encoding: str
):
    facts = ["Remove from the packing list:\n- Guidebook\n- Spare cable", "* Keep the map"]
    path = tmp_path / "reviewed.md"
    path.write_text("\n \n".join(facts), encoding=encoding, newline="\r\n")
    rpc.reply("memory.import", {"entries": []})
    code, _, _ = run_cli(
        "external",
        "import-memory",
        "hermes",
        "--path",
        "/source.md",
        "--agent",
        "coder",
        "--scope",
        "user",
        "--entries-file",
        str(path),
        "--json",
    )
    assert code == 0
    assert rpc.params("memory.import")["entries"] == facts


@pytest.mark.parametrize("owner,scope", [("--agent", "user"), ("--project", "project")])
def test_saved_memory_import_with_failed_refresh_links_the_same_owner(
    rpc: FakeRpc, run_cli: RunCli, owner: str, scope: str
) -> None:
    rpc.reply(
        "memory.import",
        {
            "entries": [{"id": 1, "content": "Keep the map"}],
            "saved_source_path": "/saved.md",
            "refresh_required": True,
        },
    )
    code, out, _ = run_cli(
        "external",
        "import-memory",
        "hermes",
        "--path",
        "/source.md",
        owner,
        "acme",
        "--scope",
        scope,
    )
    assert code == 0 and rpc.methods == ["memory.import"]
    assert "Keep the map" in out and "/saved.md" in out
    follow = shlex.split(out.splitlines()[-1].removeprefix("Next: "))
    assert follow[:4] == ["vbot", "memory", "list", "acme"]
    assert ("--project" in follow) == (owner == "--project")
    assert {"--host", "--port", "--data-dir"} <= set(follow)


def test_missing_reviewed_memory_file_has_json_error(run_cli: RunCli, tmp_path: Path):
    code, out, _ = run_cli(
        "external",
        "import-memory",
        "hermes",
        "--path",
        "/source.md",
        "--agent",
        "coder",
        "--scope",
        "user",
        "--entries-file",
        str(tmp_path / "missing.txt"),
        "--json",
    )
    assert code == 2
    assert json.loads(out)["error"]["code"] == "invalid_entries_file"


def test_external_import_session_can_return_a_preexisting_destination(
    rpc: FakeRpc, run_cli: RunCli
):
    rpc.reply(
        "external.import_session",
        {"source": "hermes", "session_id": "stored", "agent_id": "coder@project", "entry_count": 4},
    )
    code, out, _ = run_cli(
        "external", "import-session", "hermes", "src", "--agent", "coder@project"
    )
    assert code == 0 and "session show stored --agent coder@project" in out
    assert "session delete" not in out and "Undo:" not in out


def test_external_import_session_distinguishes_default_workspace_and_project(
    rpc: FakeRpc, run_cli: RunCli
):
    args = ("external", "import-session", "hermes", "src", "--agent", "coder", "--json")
    with pytest.raises(SystemExit) as error:
        run_cli(*args, "--workspace", "--working-project", "desk")
    assert error.value.code == 2 and not rpc.calls
    method = "external.import_session"
    rpc.reply(method, {"session_id": "stored"})
    assert run_cli(*args)[0] == 0
    assert "working_project_id" not in rpc.params(method)
    assert run_cli(*args, "--workspace")[0] == 0
    assert rpc.calls[-1][1]["working_project_id"] is None
    assert run_cli(*args, "--working-project", "workspace")[0] == 0
    assert rpc.calls[-1][1]["working_project_id"] == "workspace"
