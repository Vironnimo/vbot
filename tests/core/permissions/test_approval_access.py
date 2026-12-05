"""Permission approvals cannot bypass hard rules or escape the prepared access."""

from pathlib import Path

import pytest

from core.permissions import (
    ApprovalRequirement,
    BoundaryContext,
    PermissionBoundary,
    PermissionCeiling,
    PermissionGrant,
    normalize_permission_rules,
)
from tests.directory_links import link_directory


def test_exact_grant_keeps_hard_refusals_and_subtree_denies(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    context = BoundaryContext(workdir=work, home=tmp_path, data_dir=tmp_path / "data")
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area", "deny": [f"Read({outside}/private)"]}),
        context,
    )
    denied = boundary.check_path(outside, "read", subtree=True)
    assert denied is not None and denied.reason == "deny_rule"
    grant = PermissionGrant(boundary)
    requirement = ApprovalRequirement.path(boundary, outside / "public", "read")
    grant.approve([requirement])
    assert grant.check_path(outside / "public", "read") is None
    other = grant.check_path(outside / "other", "read")
    denied = grant.check_path(outside / "private", "read")
    assert other is not None and other.reason == "not_permitted"
    assert denied is not None and denied.reason == "deny_rule"
    assert PermissionGrant(boundary).check_path(outside / "public", "read") is not None


@pytest.mark.asyncio
async def test_rejected_canonical_command_is_not_asked_again(tmp_path: Path) -> None:
    import asyncio

    from core.permissions import PermissionApprovalRejected
    from core.runs import ChatRunManager, Run
    from core.tools._permission_preflight import authorize_command
    from tests.core.permissions.command_check_support import FakeAnalyzer, fake_checker, plan
    from tests.core.tools.tools_test_support import make_context

    work = tmp_path / "work"
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"commands": "listed", "allow": ["Shell(echo *)"]}),
        BoundaryContext(workdir=work, home=tmp_path, data_dir=tmp_path / "data"),
    )
    checker = fake_checker(FakeAnalyzer(plan("git status")))
    manager = ChatRunManager()
    run = Run(run_id="commands", agent_id="a", session_id="s")

    async def approval(context, reason, requirements, arguments, cwd):
        return await manager.request_approval(
            run,
            {},
            [key for item in requirements for key in item.suppression_keys()],
            [item.suppression_key for item in requirements],
        )

    context = make_context("bash", permissions=boundary, cwd=work, approval_hook=approval)

    async def invoke(command):
        await authorize_command(
            context,
            checker,
            arguments={"command": command},
            cwd=work,
            env={},
            command=command,
            shell="bash",
        )

    pending = asyncio.create_task(invoke("git status"))
    await asyncio.sleep(0)
    # The analyzer runs asynchronously; wait until the observable request exists.
    while not manager.approvals_snapshot()["requests"]:
        await asyncio.sleep(0)
    request = manager.approvals_snapshot()["requests"][0]
    assert manager.resolve_approval(request["id"], "reject")
    with pytest.raises(PermissionApprovalRejected, match="user declined"):
        await pending
    with pytest.raises(PermissionApprovalRejected, match="user declined"):
        await invoke("  git 'status'  ")
    assert manager.approvals_snapshot()["requests"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("hook", ["records", "none"])
async def test_run_that_nobody_approves_in_refuses_without_asking(
    tmp_path: Path, hook: str
) -> None:
    from core.permissions import PermissionApprovalUnavailable
    from core.tools._permission_preflight import authorize_paths
    from tests.core.tools.tools_test_support import make_context

    work, outside = tmp_path / "work", tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    # Without a hook nobody can answer (a Cron Run); a refusing boundary only lets it record.
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(
            workdir=work,
            home=tmp_path,
            data_dir=tmp_path / "data",
            refuses_approvals=hook == "records",
        ),
    )
    recorded = []

    async def record(context, reason, requirements, arguments, cwd):
        recorded.append([item.target for item in requirements])
        return True  # An answer is ignored: nobody was asked.

    context = make_context(
        "read",
        permissions=boundary,
        cwd=work,
        approval_hook=record if hook == "records" else None,
    )
    with pytest.raises(PermissionApprovalUnavailable, match="Nobody approves") as refused:
        await authorize_paths(context, [(outside / "notes.txt", "read", {})], arguments={})
    assert "final reply" in str(refused.value)
    assert not context.approval_requested
    assert len(recorded) == (1 if hook == "records" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["path", "command"])
async def test_approved_target_cannot_retarget_to_an_already_allowed_link(
    tmp_path: Path, mode: str
) -> None:
    import os

    from core.tools._permission_preflight import authorize_command, authorize_paths
    from core.tools.contracts import ToolContractError
    from tests.core.permissions.command_check_support import FakeAnalyzer, fake_checker, plan
    from tests.core.tools.tools_test_support import make_context
    from tests.directory_links import link_directory

    work, outside = tmp_path / "work", tmp_path / "outside"
    allowed = work / "allowed"
    outside.mkdir()
    allowed.mkdir(parents=True)
    link = work / "link"
    link_directory(link, outside)
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=work, home=tmp_path, data_dir=tmp_path / "data"),
    )
    execution = {"computer_id": "server", "allowed_computer_ids": ["server"]}

    async def approval(context, reason, requirements, arguments, cwd):
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()
        link_directory(link, allowed)
        return True

    async def refresh(force: bool):
        assert force
        return boundary, execution

    context = make_context(
        "read",
        cwd=work,
        permissions=boundary,
        approval_hook=approval,
        approval_refresh_hook=refresh,
    )
    with pytest.raises(ToolContractError, match="changed"):
        if mode == "path":
            await authorize_paths(context, [(link / "file", "read", {})], arguments={})
        else:
            checker = fake_checker(FakeAnalyzer(plan("cat file", reads=[link / "file"])))
            await authorize_command(
                context, checker, arguments={}, cwd=work, env={}, command="cat file", shell="bash"
            )


@pytest.mark.asyncio
async def test_mixed_path_and_url_checks_share_one_exact_request(tmp_path: Path) -> None:
    from core.tools._permission_preflight import authorize_accesses
    from tests.core.tools.tools_test_support import make_context

    work, outside = tmp_path / "work", tmp_path / "outside"
    boundary = PermissionBoundary.build(
        normalize_permission_rules(
            {"read": "work_area", "web": "listed", "deny": [f"Read({outside}/private)"]}
        ),
        BoundaryContext(
            workdir=work, home=tmp_path, data_dir=tmp_path / "data", loopback_port=1234
        ),
    )
    execution = {"computer_id": "server", "allowed_computer_ids": ["server"]}
    requests = []
    refreshes = []

    async def approval(context, reason, requirements, arguments, cwd):
        requests.append(requirements)
        return True

    async def refresh(force: bool):
        refreshes.append(force)
        return boundary, execution

    context = make_context(
        "image",
        cwd=work,
        permissions=boundary,
        approval_hook=approval,
        approval_refresh_hook=refresh,
    )
    await authorize_accesses(
        context, [(outside, "read", {"filtered": True})], ["https://example.com/a"], arguments={}
    )
    assert len(requests) == 1 and len(requests[0]) == 2
    assert context.permission_access.search_read_allowed(outside / "file", outside)
    assert not context.permission_access.search_read_allowed(outside / "private", outside)
    from core.permissions import PermissionGrant

    assert not PermissionGrant(boundary).search_read_allowed(outside / "file", outside)
    assert context.permission_access.check_url("https://EXAMPLE.COM./a") is None
    assert context.permission_access.check_url("https://example.com/b") is not None
    hard = context.permission_access.check_url("http://localhost:1234/")
    assert hard is not None and hard.reason == "protected_location"
    await context.revalidate_permissions()
    assert refreshes == [True, False]


def test_generated_output_grant_is_limited_to_one_folder_and_keeps_hard_denies(
    tmp_path: Path,
) -> None:
    work, outside = tmp_path / "work", tmp_path / "outside"
    boundary = PermissionBoundary.build(
        normalize_permission_rules(
            {"read": "work_area", "write": "work_area", "deny": [f"Edit({outside}/secret.png)"]}
        ),
        BoundaryContext(workdir=work, home=tmp_path, data_dir=tmp_path / "data"),
    )
    grant = PermissionGrant(boundary)
    grant.approve([ApprovalRequirement.path(boundary, outside, "write")])
    assert grant.output_write_allowed(outside / "image.png", outside)
    assert not grant.output_write_allowed(outside / "secret.png", outside)
    assert not grant.output_write_allowed(outside / "nested" / "image.png", outside)
    assert not PermissionGrant(boundary).output_write_allowed(outside / "image.png", outside)
    outside.mkdir()
    linked = tmp_path / "linked"
    link_directory(linked, outside)
    grant.approve([ApprovalRequirement.path(boundary, linked, "write")])
    assert grant.output_write_allowed(linked / "image.png", linked)
    assert not grant.output_write_allowed(linked / "secret.png", linked)


@pytest.mark.asyncio
async def test_path_approval_preparation_and_rechecks_run_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from core.tools._permission_preflight import authorize_paths
    from tests.core.tools.tools_test_support import make_context

    loop_thread = threading.get_ident()
    checks: list[int] = []
    original = PermissionBoundary.check_path

    def checked(boundary, *args, **kwargs):
        checks.append(threading.get_ident())
        return original(boundary, *args, **kwargs)

    monkeypatch.setattr(PermissionBoundary, "check_path", checked)
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    context = make_context("read", cwd=tmp_path, permissions=boundary)
    await authorize_paths(context, [(tmp_path / "file", "read", {})], arguments={})
    await context.revalidate_permissions()
    assert len(checks) >= 2 and all(thread != loop_thread for thread in checks)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["paths", "urls", "command", "argv"])
async def test_unrestricted_preflight_needs_no_permission_workers_or_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from unittest.mock import AsyncMock

    from core.tools import _permission_preflight as preflight
    from tests.core.permissions.command_check_support import FakeAnalyzer, fake_checker
    from tests.core.tools.tools_test_support import make_context

    worker = AsyncMock(side_effect=AssertionError("unrestricted access entered a worker"))
    refresh = AsyncMock(side_effect=AssertionError("unrestricted access refreshed its rules"))
    monkeypatch.setattr(preflight, "run_permission_decision", worker)
    context = make_context("read", cwd=tmp_path, approval_refresh_hook=refresh)
    checker = fake_checker(FakeAnalyzer())
    if operation == "paths":
        await preflight.authorize_paths(context, [(tmp_path, "read", {})], arguments={})
    elif operation == "urls":
        await preflight.authorize_urls(context, ["https://example.test/a"], arguments={})
    elif operation == "command":
        await preflight.authorize_command(
            context, checker, arguments={}, cwd=tmp_path, env={}, command="echo ok", shell="bash"
        )
    else:
        await preflight.authorize_command(
            context, checker, arguments={}, cwd=tmp_path, env={}, argv=["echo", "ok"]
        )
    await context.revalidate_permissions()
    worker.assert_not_awaited()
    refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", ["approval", "folder", "review"])
async def test_unrestricted_call_refreshes_authority_after_a_real_wait(
    tmp_path: Path, wait: str
) -> None:
    from unittest.mock import AsyncMock

    from tests.core.tools.tools_test_support import make_context

    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    refresh = AsyncMock(return_value=(boundary, {"computer_id": "server"}))
    context = make_context(
        "bash",
        cwd=tmp_path,
        approval_hook=AsyncMock(return_value="permitted" if wait == "folder" else True),
        approval_refresh_hook=refresh,
    )
    if wait == "approval":
        assert await context.request_approval(
            "review", [ApprovalRequirement.review("command")], arguments={}
        )
        assert context.invocation_approved({})
    elif wait == "folder":
        read = ApprovalRequirement.path(boundary, tmp_path / "library", "read")
        assert await context.authorize([read], reason="Permission Rules", arguments={})
        assert not context.invocation_approved({})
        assert not context.permission_access.permits(read)
    await context.revalidate_permissions(force_refresh=wait == "review")
    refresh.assert_awaited_once_with(True)
    assert context.permissions is boundary
    assert context.permission_access.boundary is boundary
    await context.revalidate_permissions()
    refresh.assert_awaited_once()


@pytest.mark.parametrize("case", ["file", "command", "host", "inherited"])
def test_session_grant_suggestion_lets_the_same_access_run(tmp_path: Path, case: str) -> None:
    from core.permissions import parse_permission_rule, suggest_session_grants

    work, notes = tmp_path / "work", tmp_path / "outside" / "notes"
    context = BoundaryContext(workdir=work, home=tmp_path / "home", data_dir=tmp_path / "data")
    rules = normalize_permission_rules(
        {"write": "work_area", "commands": "listed", "web": "listed", "allow": ["Shell(ls *)"]}
    )
    ceilings: tuple[PermissionCeiling, ...] = ()
    if case == "inherited":
        parent = PermissionBoundary.build(
            normalize_permission_rules({"commands": "listed"}), context
        )
        ceiling = parent.ceiling(source="parent")
        assert ceiling is not None
        ceilings = (ceiling,)
    boundary = PermissionBoundary.build(rules, context, ceilings=ceilings)

    def text(rule: str) -> str:
        return parse_permission_rule(rule).text

    expected: tuple[tuple[str, ...], tuple[str, ...] | None]
    if case == "file":
        requirement = ApprovalRequirement.path(boundary, notes / "Today.md", "write")
        expected = ((text(f"Edit({notes})"),), (text(f"Edit({notes / 'Today.md'})"),))
    elif case == "host":
        requirement = ApprovalRequirement.host("example.org", "connect")
        expected = (("Web(example.org)",), None)
    else:
        identity = [("npm", True), ("test", True), ("--", True), ("$WATCH", False)]
        requirement = ApprovalRequirement.command(
            "npm test -- $WATCH", shell="bash", cwd=work, identity=identity
        )
        expected = (("Shell(npm test *)",), None)

    suggestion = suggest_session_grants(boundary, [requirement], is_dir=lambda _path: False)

    # Inherited limits are never widened, so nothing a Session could remember helps there.
    if case == "inherited":
        assert suggestion is None
        return
    assert suggestion is not None
    assert (suggestion.rules, suggestion.exact) == expected
    widened = boundary.with_agent_allow(parse_permission_rule(rule) for rule in suggestion.rules)
    assert widened is not None
    if case == "file":
        assert widened.check_path(notes / "Other.md", "write") is None
        assert widened.check_path(notes.parent / "elsewhere.md", "write") is not None
    elif case == "host":
        assert widened.check_host("example.org", "connect", by_program=True) is None


def test_folder_choice_covers_library_reads_only_in_the_requesting_session(tmp_path: Path) -> None:
    from core.permissions import permitted_folder_reads, suggest_session_grants

    package = tmp_path / "Lib" / "mcp" / "client"
    auth = package / "auth"
    context = BoundaryContext(
        workdir=tmp_path / "work", home=tmp_path, data_dir=package / "vbot-data"
    )
    rules = normalize_permission_rules(
        {"read": "work_area", "commands": "listed", "deny": [f"Read({package}/private)"]}
    )
    parent = PermissionBoundary.build(rules, context)
    ceiling = parent.ceiling(source="parent")
    assert ceiling is not None
    boundary = PermissionBoundary.build(None, context, ceilings=(ceiling,))
    search = ApprovalRequirement.path(
        boundary, auth / "oauth2.py", "read", subtree=True, filtered=True
    )
    suggestion = suggest_session_grants(boundary, [search], is_dir=lambda _: False)
    assert suggestion is not None
    assert suggestion.folders[:2] == (auth.as_posix(), package.as_posix())
    assert not suggestion.rules and not suggestion.choose_folder
    allowed = boundary.with_read_folder(suggestion.folders[1])
    sibling = ApprovalRequirement.path(boundary, package / "stdio" / "win32.py", "read")
    assert permitted_folder_reads(allowed, [search, sibling])
    assert not permitted_folder_reads(boundary, [search])
    together = suggest_session_grants(boundary, [search, sibling])
    assert together and together.choose_folder and together.folders[0] == package.as_posix()
    assert boundary.ceiling(source="parent") == allowed.ceiling(source="parent")
    # A terminal started under the widened scope cannot be attached under the old scope.
    assert not boundary.scope_fingerprints() <= allowed.scope_fingerprints()
    assert allowed.check_path(auth, "write") is not None
    assert allowed.check_path(auth, "start_dir") is not None
    for path in (package.parent, package / "private", package / "vbot-data" / "settings"):
        assert allowed.check_path(path, "read") is not None
    assert not permitted_folder_reads(allowed, [search, ApprovalRequirement.review("command")])
    assert not permitted_folder_reads(
        allowed, [search, ApprovalRequirement.path(boundary, package.parent / "else.py", "read")]
    )
    # In vBot's data folder only folders inside it are offered: a wider one opens none of it.
    logs = package / "vbot-data" / "logs"
    log_read = ApprovalRequirement.path(boundary, logs / "vbot.log", "read")
    in_data = suggest_session_grants(boundary, [log_read], is_dir=lambda _: False)
    assert in_data is not None
    assert in_data.folders == (logs.as_posix(), (package / "vbot-data").as_posix())
    cron = parent.ceiling(source="cron")
    assert cron is not None
    assert (
        suggest_session_grants(
            PermissionBoundary.build(None, context, ceilings=(ceiling, cron)), [search]
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("unpaired", [False, True])
async def test_command_preflight_accounts_for_every_refused_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unpaired: bool
) -> None:
    from dataclasses import replace

    from core.permissions import PermissionDenied
    from core.tools._permission_preflight import authorize_command
    from tests.core.permissions.command_check_support import FakeAnalyzer, fake_checker, plan
    from tests.core.tools.tools_test_support import make_context

    work, outside = tmp_path / "work", tmp_path / "outside"
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"write": "work_area", "commands": "listed", "web": "listed"}),
        BoundaryContext(workdir=work, home=tmp_path, data_dir=tmp_path / "data"),
    )
    checker = fake_checker(
        FakeAnalyzer(
            plan("fetch", writes=[outside], urls=["https://web.example/a"], hosts=["ssh.example"])
        )
    )
    requests = []

    async def approval(context, reason, requirements, arguments, cwd):
        requests.append(requirements)
        return True

    async def refresh(force: bool):
        return boundary, {"computer_id": "desktop"}

    context = make_context(
        "bash",
        cwd=work,
        permissions=boundary,
        execution={"computer_id": "desktop"},
        approval_hook=approval,
        approval_refresh_hook=refresh,
    )
    if unpaired:
        prepare = checker.prepare_line

        async def without_requirement(*args, **kwargs):
            prepared, decision = await prepare(*args, **kwargs)
            refusal, _ = decision.refused[-1]
            return prepared, replace(decision, refused=(*decision.refused[:-1], (refusal, None)))

        monkeypatch.setattr(checker, "prepare_line", without_requirement)
        with pytest.raises(PermissionDenied) as error:
            await authorize_command(
                context, checker, arguments={}, cwd=work, env={}, command="fetch", shell="bash"
            )
        assert error.value.refusal.reason == "not_permitted"
        assert not requests
        return

    await authorize_command(
        context, checker, arguments={}, cwd=work, env={}, command="fetch", shell="bash"
    )
    assert len(requests) == 1
    assert {item.kind for item in requests[0]} == {"command", "path", "url", "host"}
    # This command runs on the server even when the Session selects a Desktop.
    assert all(item.computer_id == "server" for item in requests[0])
    await context.revalidate_permissions()
    assert len(requests) == 1
