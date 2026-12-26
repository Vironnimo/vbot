"""MCP: setup text from other clients becomes connections, and its secrets become credentials."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import replace
from typing import Any

import pytest

from resources.extensions.mcp._management import register_management
from resources.extensions.mcp.client import ConnectionRunner
from tests.resources.extensions.mcp.mcp_test_support import start_service

_TOKEN = "ghp_secretSentinel0123456789abcdefABCDEF"

_CLAUDE_DESKTOP = json.dumps(
    {
        "mcpServers": {
            "filesystem": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\Users\\me"],
            },
            "github": {
                "command": "docker",
                "args": ["run", "-i", "--rm", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN", "github"],
                "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": _TOKEN, "LOG_LEVEL": "debug"},
            },
            "Brave Search": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-brave-search"],
                "env": {"BRAVE_API_KEY": "YOUR_API_KEY_HERE"},
                "alwaysAllow": ["search"],
            },
            "notion": {"url": "https://mcp.notion.com/mcp"},
            "legacy": {
                "serverUrl": "https://example.com/sse",
                "headers": {"Authorization": "Bearer ${env:EXAMPLE_TOKEN}"},
            },
        }
    }
)
_VS_CODE = """// .vscode/mcp.json
{
  "inputs": [
    {"type": "promptString", "id": "key", "description": "Perplexity API key", "password": true}
  ],
  "servers": {
    "perplexity": {
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "server-perplexity-ask"],
      "env": {"PERPLEXITY_API_KEY": "${input:key}"},
    },
    "git": {"command": "uvx", "args": ["mcp-server-git", "--repository", "${workspaceFolder}"]},
    "remote": {
      "type": "http", "url": "https://example.com/mcp", "headers": {"X-Key": "${env:KEY}"}
    },
    "team": {"url": "https://example.com/team/mcp", "headers": {"X-Team": "${env:TEAM}"}},
  },
}"""
_CODEX = """[mcp_servers.linear]
url = "https://mcp.linear.app/mcp"
bearer_token_env_var = "LINEAR_TOKEN"
"""


def _server(preview: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in preview["servers"] if item["name"] == name)


def _shape(item: dict[str, Any]) -> dict[str, Any]:
    connection = item["connection"]
    return {
        "id": item["id"],
        "transport": connection["transport"],
        "target": connection.get("command") or connection.get("url"),
        "args": connection.get("args", []),
        "environment": connection.get("environment", {}),
        "credentials": [
            (credential["target"], credential["name"], credential["state"])
            for credential in item["credentials"]
        ],
        "enabled": item["enabled"],
        "selected": item["selected"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(
            _CLAUDE_DESKTOP,
            {
                "filesystem": {
                    "id": "filesystem",
                    "transport": "stdio",
                    "target": "npx",
                    "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\Users\\me"],
                    "environment": {},
                    "credentials": [],
                    "enabled": True,
                    "selected": True,
                },
                "github": {
                    "id": "github",
                    "transport": "stdio",
                    "target": "docker",
                    "args": ["run", "-i", "--rm", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN", "github"],
                    "environment": {"LOG_LEVEL": "debug"},
                    # A literal token is stored as a credential on import.
                    "credentials": [
                        (
                            "GITHUB_PERSONAL_ACCESS_TOKEN",
                            "MCP_GITHUB_PERSONAL_ACCESS_TOKEN",
                            "provided",
                        )
                    ],
                    "enabled": True,
                    "selected": True,
                },
                "Brave Search": {
                    "id": "brave_search",
                    "transport": "stdio",
                    "target": "npx",
                    "args": ["-y", "@modelcontextprotocol/server-brave-search"],
                    "environment": {},
                    # A placeholder is never stored: the key is still to be set.
                    "credentials": [("BRAVE_API_KEY", "MCP_BRAVE_SEARCH_BRAVE_API_KEY", "missing")],
                    "enabled": False,
                    "selected": True,
                },
                "notion": {
                    "id": "notion",
                    "transport": "auto",
                    "target": "https://mcp.notion.com/mcp",
                    "args": [],
                    "environment": {},
                    "credentials": [],
                    "enabled": True,
                    "selected": True,
                },
                "legacy": {
                    "id": "legacy",
                    "transport": "auto",
                    "target": "https://example.com/sse",
                    "args": [],
                    "environment": {},
                    # A header keeps its complete value, so a partial reference is missing.
                    "credentials": [("Authorization", "MCP_LEGACY_AUTHORIZATION", "missing")],
                    "enabled": False,
                    "selected": True,
                },
            },
            id="claude-desktop",
        ),
        pytest.param(
            _VS_CODE,
            {
                "perplexity": {
                    "id": "perplexity",
                    "transport": "stdio",
                    "target": "npx",
                    "args": ["-y", "server-perplexity-ask"],
                    "environment": {},
                    "credentials": [("PERPLEXITY_API_KEY", "MCP_PERPLEXITY_API_KEY", "missing")],
                    "enabled": False,
                    "selected": True,
                },
                "git": {
                    "id": "git",
                    "transport": "stdio",
                    "target": "uvx",
                    "args": ["mcp-server-git", "--repository", "${workspaceFolder}"],
                    "environment": {},
                    "credentials": [],
                    # An editor variable vBot cannot fill in leaves it disabled.
                    "enabled": False,
                    "selected": True,
                },
                "remote": {
                    "id": "remote",
                    "transport": "http",
                    "target": "https://example.com/mcp",
                    "args": [],
                    "environment": {},
                    # A whole ${env:NAME} keeps naming that variable.
                    "credentials": [("X-Key", "KEY", "set")],
                    "enabled": True,
                    "selected": True,
                },
                "team": {
                    "id": "team",
                    "transport": "auto",
                    "target": "https://example.com/team/mcp",
                    "args": [],
                    "environment": {},
                    # A variable the vBot host does not have still needs a value.
                    "credentials": [("X-Team", "TEAM", "missing")],
                    "enabled": False,
                    "selected": True,
                },
            },
            id="vs-code-with-comments",
        ),
        pytest.param(
            'npx -y @modelcontextprotocol/server-filesystem C:\\data "C:\\Program Files\\x"\n'
            "https://mcp.deepwiki.com/sse",
            {
                "filesystem": {
                    "id": "filesystem",
                    "transport": "stdio",
                    "target": "npx",
                    "args": [
                        "-y",
                        "@modelcontextprotocol/server-filesystem",
                        "C:\\data",
                        "C:\\Program Files\\x",
                    ],
                    "environment": {},
                    "credentials": [],
                    "enabled": True,
                    "selected": True,
                },
                "deepwiki": {
                    "id": "deepwiki",
                    "transport": "auto",
                    "target": "https://mcp.deepwiki.com/sse",
                    "args": [],
                    "environment": {},
                    "credentials": [],
                    "enabled": True,
                    "selected": True,
                },
            },
            id="command-line-and-url",
        ),
        pytest.param(
            "claude mcp add --transport stdio airtable --scope user "
            "--env AIRTABLE_API_KEY=YOUR_KEY -- npx -y airtable-mcp-server --api-key " + _TOKEN,
            {
                "airtable": {
                    "id": "airtable",
                    "transport": "stdio",
                    "target": "npx",
                    "args": ["-y", "airtable-mcp-server", "--api-key", _TOKEN],
                    "environment": {},
                    "credentials": [("AIRTABLE_API_KEY", "MCP_AIRTABLE_API_KEY", "missing")],
                    "enabled": False,
                    # A secret in the arguments cannot become a credential: not chosen.
                    "selected": False,
                },
            },
            id="claude-mcp-add",
        ),
        *[
            pytest.param(
                source,
                {
                    "linear": {
                        "id": "linear",
                        "transport": "auto",
                        "target": "https://mcp.linear.app/mcp",
                        "args": [],
                        "environment": {},
                        "credentials": [("Authorization", "MCP_LINEAR_AUTHORIZATION", "missing")],
                        "enabled": False,
                        "selected": True,
                    },
                },
                id=f"codex-toml-{form}",
            )
            for form, source in (
                ("table", _CODEX),
                (
                    "inline",
                    'mcp_servers = { linear = { url = "https://mcp.linear.app/mcp", '
                    'bearer_token_env_var = "LINEAR_TOKEN" } }',
                ),
            )
        ],
    ],
)
async def test_preview_reads_each_client_format_without_saving(host, monkeypatch, source, expected):
    monkeypatch.setenv("KEY", "from-the-environment")
    monkeypatch.delenv("TEAM", raising=False)
    service, _registry = await start_service(
        replace(host, resolve_credential=lambda key: os.environ.get(key, ""))
    )
    try:
        preview = await service.management.manage("import", {"source": source})

        assert {item["name"]: _shape(item) for item in preview["servers"]} == expected
        assert service.store is not None and service.store.load() == {}
        # A credential's value never leaves the preview; only a secret that cannot
        # become a credential stays in the connection, which is then not chosen.
        for item in preview["servers"]:
            assert _TOKEN not in json.dumps(item["credentials"])
            assert _TOKEN not in json.dumps(item["connection"]) or not item["selected"]
            # It is saved enabled only when nothing is left to fill in.
            missing = any(credential["state"] == "missing" for credential in item["credentials"])
            assert item["enabled"] is not (missing or item["unresolved"] or item["disabled"])
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_import_stores_secrets_as_credentials_and_never_replaces_a_connection(
    host, monkeypatch, caplog
):
    started: list[str] = []
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: started.append(runner.id))
    service, _registry = await start_service(host)
    try:
        await service.management.manage(
            "save", {"connection": {"id": "notion", "transport": "stdio", "command": "kept"}}
        )
        started.clear()
        preview = await service.management.manage("import", {"source": _CLAUDE_DESKTOP})
        notion = _server(preview, "notion")
        assert (notion["conflict"], notion["selected"]) == (True, False)
        with pytest.raises(ValueError, match="notion: connection notion already exists"):
            await service.management.manage(
                "import", {"source": _CLAUDE_DESKTOP, "apply": True, "servers": ["notion"]}
            )

        with caplog.at_level(logging.INFO):
            result = await service.management.manage(
                "import",
                {
                    "source": _CLAUDE_DESKTOP,
                    "apply": True,
                    "servers": ["github", "Brave Search", "notion"],
                    "ids": {"notion": "notion_remote"},
                },
            )

        saved = service.store.load() if service.store is not None else {}
        assert [item["id"] for item in result["imported"]] == [
            "github",
            "brave_search",
            "notion_remote",
        ]
        assert saved["notion"]["command"] == "kept"
        assert saved["github"]["credential_environment"] == {
            "GITHUB_PERSONAL_ACCESS_TOKEN": "MCP_GITHUB_PERSONAL_ACCESS_TOKEN"
        }
        assert host.resolve_credential("MCP_GITHUB_PERSONAL_ACCESS_TOKEN") == _TOKEN
        # A connection whose credential is still missing is saved disabled.
        assert saved["brave_search"]["enabled"] is False
        assert _server_status(result, "brave_search")["missing_credentials"] == [
            "MCP_BRAVE_SEARCH_BRAVE_API_KEY"
        ]
        assert started == ["github", "notion_remote"]
        assert _TOKEN not in json.dumps(saved) + json.dumps(result) + caplog.text
        assert "MCP connections imported" in caplog.text
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("competing_id", "winner", "expected"),
    [
        pytest.param("race", "accepted-secret", "accepted-secret", id="same-id"),
        pytest.param("race_api", "accepted-secret", "accepted-secret", id="same-credential"),
        # Only the check under the save lock sees this missing reference
        # after both preflights pass.
        pytest.param("race_api", "${env:mcp_race_api_key}", "", id="windows-missing-reference"),
    ],
)
async def test_competing_import_cannot_change_the_winning_connection_or_credential(
    host, monkeypatch, competing_id, winner, expected
):
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    monkeypatch.setattr("core.secrets.store.CREDENTIAL_NAMES_IGNORE_CASE", True)
    service, _registry = await start_service(host)
    try:
        saving, release, competing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        store_connections = service._store_connections

        async def blocked_save(records):
            saving.set()
            await release.wait()
            await store_connections(records)

        monkeypatch.setattr(service, "_store_connections", blocked_save)

        async def import_competing(value, *, announce=False):
            if announce:
                competing.set()
            identifier = competing_id if announce else "race"
            variable = "KEY" if identifier == "race_api" else "API_KEY"
            return await service.management.manage(
                "import",
                {
                    "source": json.dumps(
                        {
                            "mcpServers": {
                                identifier: {"command": "unused", "env": {variable: value}}
                            }
                        }
                    ),
                    "apply": True,
                },
            )

        first = asyncio.create_task(import_competing(winner))
        await saving.wait()
        second = asyncio.create_task(import_competing("rejected-secret", announce=True))
        await competing.wait()
        release.set()
        outcomes = await asyncio.gather(first, second, return_exceptions=True)
        assert isinstance(outcomes[0], dict)
        assert isinstance(outcomes[1], ValueError)
        assert host.resolve_credential("MCP_RACE_API_KEY") == expected
        assert service.store is not None and set(service.store.load()) == {"race"}
    finally:
        await service.close()


def _server_status(result: dict[str, Any], identifier: str) -> dict[str, Any]:
    return next(item for item in result["imported"] if item["id"] == identifier)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "occupied", ["value", "binding", "batch", "concurrent", "reference-first", "reference-last"]
)
async def test_import_generated_credentials_do_not_share_an_occupied_name(
    host, monkeypatch, occupied
):
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    name = "MCP_TEAM_SERVICE_API_KEY"
    alias = {"command": "unused", "env": {"API_KEY": "${env:" + name + "}"}}

    async def write(key, value, *, expected=None):
        assert occupied == "concurrent", "Preflight must reject the conflict before any write"
        if key == name and value:
            # An equal value arrived after preflight. It must survive rollback.
            host.set_credential(name, value)
        return await host.set_credential_async(key, value, expected=expected)

    service, _registry = await start_service(replace(host, set_credential_async=write))
    register_management(service.api, service.management.manage)
    invoke = service.api.operations.invoke
    servers = {"team_service": {"command": "unused", "env": {"API_KEY": "new-secret"}}}
    try:
        if occupied == "value":
            host.set_credential(name, "existing-secret")
        elif occupied == "binding":
            await invoke(
                "save",
                {
                    "connection": {
                        "id": "kept",
                        "transport": "stdio",
                        "command": "unused",
                        "credential_environment": {"TOKEN": name},
                        "enabled": False,
                    }
                },
            )
        elif occupied == "batch":
            servers["team"] = {"command": "unused", "env": {"SERVICE_API_KEY": "other-secret"}}
        elif occupied == "reference-first":
            servers = {"alias": alias, **servers}
        elif occupied == "reference-last":
            servers["alias"] = alias
        assert service.store is not None
        before = service.store.load()
        secret_before = "new-secret" if occupied == "concurrent" else host.resolve_credential(name)
        with pytest.raises(ValueError):
            await invoke("import", {"source": json.dumps({"mcpServers": servers}), "apply": True})
        assert service.store.load() == before
        assert host.resolve_credential(name) == secret_before

        # Explicit references may share even a missing credential. The deselected
        # server that would generate the same name does not participate.
        await invoke(
            "import",
            {
                "source": json.dumps({"mcpServers": {**servers, "alias": alias, "other": alias}}),
                "servers": ["alias", "other"],
                "apply": True,
            },
        )
        saved = service.store.load()
        assert saved["alias"]["credential_environment"] == {"API_KEY": name}
        assert saved["other"]["credential_environment"] == {"API_KEY": name}
        assert host.resolve_credential(name) == secret_before
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_case", [True, False], ids=["windows", "linux"])
@pytest.mark.parametrize(
    "reference_first", [True, False], ids=["reference-first", "reference-last"]
)
async def test_import_compares_selected_references_by_host_credential_name(
    host, monkeypatch, ignore_case, reference_first
):
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    monkeypatch.setattr("core.secrets.store.CREDENTIAL_NAMES_IGNORE_CASE", ignore_case)
    service, _registry = await start_service(host)
    servers = {
        "team": {"command": "unused", "env": {"API_KEY": _TOKEN}},
        "alias": {"url": "https://example.com", "headers": {"X-Key": "${env:mcp_team_api_key}"}},
    }
    if reference_first:
        servers = dict(reversed(servers.items()))
    try:
        assert service.store is not None
        arguments = {"source": json.dumps({"mcpServers": servers}), "apply": True}
        if ignore_case:
            with pytest.raises(ValueError):
                await service.management.manage("import", arguments)
            assert service.store.load() == {}
            assert host.resolve_credential("MCP_TEAM_API_KEY") == ""
        else:
            await service.management.manage("import", arguments)
            saved = service.store.load()
            assert saved["alias"]["credential_headers"] == {"X-Key": "mcp_team_api_key"}
            assert saved["alias"]["enabled"] is False
            assert host.resolve_credential("MCP_TEAM_API_KEY") == _TOKEN
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_key"),
    [
        ("store", ""),
        ("credential", ""),
        ("committed", "key-secret"),
        ("cancelled", "key-secret"),
        ("changed", "newer-external-value"),
        ("reference-windows", "key-secret"),
        ("reference-linux", ""),
    ],
)
async def test_failed_import_cleans_only_uncommitted_unchanged_credentials(
    host, monkeypatch, failure, expected_key
):
    monkeypatch.setattr(ConnectionRunner, "start", lambda runner: None)
    other_reference = failure in {"reference-windows", "reference-linux"}
    if other_reference:
        monkeypatch.setattr(
            "core.secrets.store.CREDENTIAL_NAMES_IGNORE_CASE", failure == "reference-windows"
        )
    set_credential = host.set_credential

    async def set_value(name, value, *, expected=None):
        if failure == "changed" and name == "MCP_RETRY_API_KEY" and not value:
            # A queued replacement commits just before the rollback's deletion.
            set_credential(name, "newer-external-value")
        accepted = await host.set_credential_async(name, value, expected=expected)
        if failure == "credential" and name.endswith("CLIENT_SECRET") and value:
            raise OSError("test-owned credential failure after writing")
        return accepted

    service, _registry = await start_service(replace(host, set_credential_async=set_value))
    source = json.dumps(
        {
            "mcpServers": {
                "retry": {
                    "command": "unused",
                    "env": {"API_KEY": "key-secret", "CLIENT_SECRET": "client-secret"},
                }
            }
        }
    )
    store_connections = service._store_connections

    async def fail_save(records):
        if other_reference:
            # The failed save left a different connection on disk. Its only
            # reference differs in case from one of the credentials just written.
            assert service.store is not None
            service.store.save(
                {
                    "other": {
                        "id": "other",
                        "transport": "stdio",
                        "command": "unused",
                        "credential_environment": {"TOKEN": "mcp_retry_api_key"},
                    }
                }
            )
        if failure in {"committed", "cancelled"}:
            # Model a worker that commits before returning an error or deferred
            # cancellation, leaving the service's in-memory projection behind.
            assert service.store is not None
            service.store.save(records)
        if failure == "cancelled":
            raise asyncio.CancelledError
        raise OSError("test-owned store failure")

    monkeypatch.setattr(service, "_store_connections", fail_save)
    try:
        with pytest.raises(asyncio.CancelledError if failure == "cancelled" else OSError):
            await service.management.manage("import", {"source": source, "apply": True})
        assert service.store is not None
        saved = service.store.load()
        committed = failure in {"committed", "cancelled"}
        assert ("retry" in saved) is committed
        assert host.resolve_credential("MCP_RETRY_CLIENT_SECRET") == (
            "client-secret" if committed else ""
        )
        assert host.resolve_credential("MCP_RETRY_API_KEY") == expected_key
        if failure in {"store", "credential"}:
            service.host = host
            monkeypatch.setattr(service, "_store_connections", store_connections)
            await service.management.manage("import", {"source": source, "apply": True})
            assert "retry" in service.store.load()
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "message"),
    [
        pytest.param('{"mcpServers": {"a": ', "not valid JSON", id="invalid-json"),
        pytest.param('{"other": {"x": 1}}', "No MCP servers found", id="no-servers"),
        pytest.param('npx "unclosed', "unclosed quote", id="unclosed-quote"),
    ],
)
async def test_unreadable_setup_text_names_the_problem(host, source, message):
    service, _registry = await start_service(host)
    try:
        with pytest.raises(ValueError, match=message):
            await service.management.manage("import", {"source": source})
    finally:
        await service.close()
