"""Contract tests of the Permission Rules language: normalization, resolution, presets."""

from __future__ import annotations

import pytest

from core.permissions import (
    PermissionRule,
    PermissionRules,
    PermissionRulesError,
    apply_preset,
    check_permission_rules,
    describe_permission_rules,
    editor_bases,
    intersect_rule_sets,
    matching_preset,
    normalize_permission_rule,
    normalize_permission_rules,
    permission_profile_catalog,
    permission_rules_to_dict,
    preset_name,
    resolve_permission_profile,
    resolve_rule_set,
)


@pytest.mark.parametrize(
    ("platform", "written", "saved", "reported"),
    [
        pytest.param("linux", "Write(src/**)", "Edit(src/**)", True, id="write-alias"),
        pytest.param("linux", "MultiEdit(src/a.py)", "Edit(src/a.py)", True, id="multiedit"),
        pytest.param("linux", "NotebookEdit(a.ipynb)", "Edit(a.ipynb)", True, id="notebookedit"),
        pytest.param("linux", "Glob(docs/**)", "Read(docs/**)", True, id="glob-alias"),
        pytest.param("linux", "Grep(docs)", "Read(docs)", True, id="grep-alias"),
        pytest.param("linux", "LS(docs)", "Read(docs)", True, id="ls-alias"),
        pytest.param("linux", "List(docs)", "Read(docs)", True, id="list-alias"),
        pytest.param("linux", "Bash(git push *)", "Shell(git push *)", True, id="bash-alias"),
        pytest.param("linux", "PowerShell(Remove-Item *)", "Shell(Remove-Item *)", True, id="ps"),
        pytest.param(
            "linux", "WebFetch(domain:Example.COM)", "Web(example.com)", True, id="webfetch"
        ),
        pytest.param("linux", "Bash(npm run test:*)", "Shell(npm run test *)", True, id="prefix"),
        pytest.param("linux", "Bash", "Shell(*)", True, id="bare-command-kind"),
        pytest.param("linux", "WebFetch", "Web(*)", True, id="bare-web-kind"),
        pytest.param("linux", "Read(//etc/hosts)", "Read(/etc/hosts)", True, id="cc-absolute"),
        pytest.param("win32", "Read(//c/Users/me)", "Read(C:/Users/me)", True, id="cc-drive"),
        pytest.param(
            "linux", "read( {WorkDir}/./docs//a/ )", "Read({workdir}/docs/a)", False, id="spacing"
        ),
        pytest.param("linux", "Shell(  git   status )", "Shell(git status)", False, id="command"),
        pytest.param("linux", "Web(*.Example.com.)", "Web(*.example.com)", False, id="subdomains"),
        pytest.param("linux", "Web(bücher.de)", "Web(xn--bcher-kva.de)", False, id="idna"),
        pytest.param("linux", "Web([::1])", "Web(::1)", False, id="ip-literal"),
        pytest.param(
            "linux",
            "Edit({project}/../shared/**)",
            "Edit({project}/../shared/**)",
            False,
            id="dotdot-after-placeholder",
        ),
        pytest.param("linux", "Read(~/notes)", "Read(~/notes)", False, id="tilde"),
        pytest.param("linux", "Read(/srv/a/../b)", "Read(/srv/b)", False, id="dotdot"),
        pytest.param(
            "win32", "Read(c:\\Users\\me\\Docs\\**)", "Read(C:/Users/me/Docs/**)", False, id="win"
        ),
        pytest.param(
            "win32", "Read(\\\\?\\C:\\x\\y. )", "Read(C:/x/y)", False, id="win-verbatim-prefix"
        ),
    ],
)
def test_rule_strings_normalize_to_their_canonical_form(
    platform: str, written: str, saved: str, reported: bool
) -> None:
    outcome = normalize_permission_rule(written, platform=platform)

    assert outcome.error is None
    assert outcome.rule is not None and outcome.rule.text == saved
    assert (outcome.note is not None) is reported


@pytest.mark.parametrize(
    ("written", "named"),
    [
        pytest.param("Foo(x)", "Foo", id="unknown-kind"),
        pytest.param("Read()", "Read", id="path-kind-without-pattern"),
        pytest.param("Read({wrkdir}/x)", "{wrkdir}", id="unknown-placeholder"),
        pytest.param("Read(docs/{workdir})", "{workdir}", id="placeholder-not-first"),
        pytest.param("Read({workdir}x)", "{workdir}", id="placeholder-without-slash"),
        pytest.param("Read(a\x01b)", "control", id="control-character"),
        pytest.param("Web(example.com:8080)", "port", id="host-with-port"),
        pytest.param("Web(ex*ample.com)", "*", id="inner-wildcard"),
        pytest.param("Web(*.10.0.0.1)", "IP", id="wildcard-ip"),
        pytest.param("Web(exa mple.com)", "host", id="host-with-space"),
        pytest.param("Shell(git\nstatus)", "line", id="multiline-command"),
        pytest.param("Read docs", "Kind(pattern)", id="no-parentheses"),
    ],
)
def test_malformed_rule_strings_are_refused_with_the_reason(written: str, named: str) -> None:
    outcome = normalize_permission_rule(written, platform="linux")

    assert outcome.rule is None
    assert outcome.error is not None and named in outcome.error


def test_a_drive_relative_pattern_is_refused_on_windows() -> None:
    outcome = normalize_permission_rule("Read(C:docs)", platform="win32")

    assert outcome.rule is None and outcome.error is not None


@pytest.mark.parametrize(
    ("value", "named"),
    [
        pytest.param([], "object", id="not-an-object"),
        pytest.param({"reed": "work_area"}, "reed", id="unknown-part"),
        pytest.param({"read": "somewhere"}, "work_area", id="unknown-read-base"),
        pytest.param({"write": "project"}, "scratch", id="unknown-write-base"),
        pytest.param({"commands": True}, "listed", id="base-of-wrong-type"),
        pytest.param({"allow": "Read(docs)"}, "list", id="rules-not-a-list"),
        pytest.param({"deny": ["Read(docs)", 3]}, "deny[1]", id="rule-not-a-string"),
        pytest.param({"deny": ["Read(docs)", "Copy(x)"]}, "deny[1]", id="rule-error-located"),
        pytest.param({"allow": ["Web(https://[::1)"]}, "allow[0]", id="incomplete-web-url"),
        pytest.param({"deny": ["Read(file://[::1/docs)"]}, "deny[0]", id="incomplete-file-url"),
        pytest.param(
            {"read": "work_area", "write": "anywhere"}, "only files it can read", id="write-wider"
        ),
    ],
)
def test_invalid_rule_sets_are_refused_naming_the_part(value: object, named: str) -> None:
    with pytest.raises(PermissionRulesError) as raised:
        normalize_permission_rules(value)

    # The editors' check reports the same problem without raising.
    check = check_permission_rules(value)
    assert named in str(raised.value)
    assert check.rules is None
    assert [problem.message for problem in check.problems] == [str(raised.value)]


def test_the_check_reports_every_problem_of_a_rule_set() -> None:
    check = check_permission_rules(
        {
            "read": "somewhere",
            "allow": ["Copy(x)", "Read(docs)", 3, "Web(https://[::1)"],
            "deny": "Read(docs)",
        }
    )

    assert [(problem.part, problem.index, problem.rule) for problem in check.problems] == [
        ("read", None, None),
        ("allow", 0, "Copy(x)"),
        ("allow", 2, None),
        ("allow", 3, "Web(https://[::1)"),
        ("deny", None, None),
    ]
    assert "allow[2]" in check.problems[2].message
    # Valid parts that do not fit together are a problem of write, not an exception.
    conflict = check_permission_rules({"read": "work_area", "write": "anywhere"})
    assert (conflict.rules, [problem.part for problem in conflict.problems]) == (None, ["write"])
    assert "can change only files it can read" in conflict.problems[0].message


def test_the_stored_form_round_trips_and_reports_rewritten_rules() -> None:
    notes: list[str] = []
    stored = {
        "read": " Work_Area ",
        "write": "scratch",
        "commands": "listed",
        "web": "any",
        "allow": ["Bash(git status)", "Shell(git status)", "Edit({scratch}/out/**)"],
        "deny": [],
    }

    rules = normalize_permission_rules(stored, notes=notes, platform="linux")
    document = permission_rules_to_dict(rules)

    assert document == {
        "read": "work_area",
        "write": "scratch",
        "commands": "listed",
        "web": "any",
        "allow": ["Shell(git status)", "Edit({scratch}/out/**)"],
        "deny": [],
    }
    assert len(notes) == 1
    assert normalize_permission_rules(document, platform="linux") == rules
    checked = check_permission_rules({**stored, "allow": iter(stored["allow"])}, platform="linux")
    assert checked.rules == rules and list(checked.notes) == notes
    assert permission_rules_to_dict(normalize_permission_rules({})) == {}
    assert normalize_permission_rules({"read": None}) == PermissionRules()


def _rules(**parts: object) -> PermissionRules:
    return normalize_permission_rules(parts, platform="linux")


_FULL_ACCESS = PermissionRules(
    read="anywhere", write="anywhere", commands="any", web="any", allow=(), deny=()
)


@pytest.mark.parametrize(
    ("levels", "expected"),
    [
        pytest.param((None, None), None, id="no-rule-set-is-full-access"),
        pytest.param((None, _rules()), None, id="a-set-that-restricts-nothing-is-full-access"),
        pytest.param(
            (_rules(allow=["Read(/docs)", "Shell(npm test)"]), None),
            None,
            id="allow-rules-alone-restrict-nothing",
        ),
        pytest.param(
            (_FULL_ACCESS, _rules(read="work_area", write="scratch", deny=["Shell(rm *)"])),
            None,
            id="the-explicit-full-set-overrides-a-restrictive-default",
        ),
        pytest.param(
            (_rules(read="anywhere"), _rules(read="work_area", write="scratch")),
            PermissionRules(read="anywhere", write="scratch"),
            id="parts-left-unset-still-inherit",
        ),
        pytest.param(
            (_rules(read="work_area"), _rules(read="anywhere", write="scratch")),
            PermissionRules(read="work_area", write="scratch"),
            id="first-level-wins-per-part",
        ),
        pytest.param(
            (_rules(read="work_area"), _rules(write="anywhere")),
            PermissionRules(read="work_area", write="work_area"),
            id="write-narrows-to-read",
        ),
        pytest.param(
            (_rules(allow=[]), _rules(allow=["Read(/docs)"], deny=["Shell(rm *)"])),
            PermissionRules(allow=(), deny=(PermissionRule("Shell", "rm *"),)),
            id="an-empty-list-is-set",
        ),
    ],
)
def test_rule_sets_resolve_per_part(
    levels: tuple[PermissionRules | None, ...], expected: PermissionRules | None
) -> None:
    assert resolve_rule_set(*levels) == expected


@pytest.mark.parametrize(
    ("platform", "first", "second", "expected"),
    [
        pytest.param("linux", None, _rules(write="scratch"), _rules(write="scratch"), id="one-set"),
        pytest.param(
            "linux",
            _rules(read="work_area", write="work_area", deny=["Shell(rm *)"]),
            _rules(write="scratch", deny=["Read(~/.ssh)"]),
            _rules(read="work_area", write="scratch", deny=["Shell(rm *)", "Read(~/.ssh)"]),
            id="stricter-bases-and-every-deny",
        ),
        pytest.param(
            "linux",
            _rules(commands="listed", allow=["Shell(git status)", "Shell(curl *)"]),
            _rules(commands="listed", allow=["Shell(git *)"]),
            _rules(commands="listed", allow=["Shell(git status)"]),
            id="commands-both-allow",
        ),
        pytest.param(
            "linux",
            _rules(commands="listed", allow=["Shell(curl *)"]),
            _rules(allow=["Shell(rm *)"]),
            _rules(commands="listed", allow=["Shell(curl *)"]),
            id="an-inert-allow-stays-inert",
        ),
        pytest.param(
            "linux",
            _rules(web="listed", allow=["Web(*.example.com)", "Web(other.org)"]),
            _rules(web="listed", allow=["Web(example.com)"]),
            _rules(web="listed", allow=["Web(*.example.com)"]),
            id="hosts-both-allow",
        ),
        pytest.param(
            "linux",
            _rules(read="work_area", allow=["Read(~/docs/api/**)", "Read(/etc)", "Read(../x)"]),
            _rules(read="work_area", allow=["Read(~/docs)"]),
            _rules(read="work_area", allow=["Read(~/docs/api/**)"]),
            id="read-allows-inside-an-allowed-folder",
        ),
        pytest.param(
            "linux",
            _rules(
                read="work_area",
                write="work_area",
                allow=["Edit(/srv/shared/**)", "Edit({workdir}/build)", "Edit({scratch}/out)"],
            ),
            _rules(write="scratch"),
            _rules(
                read="work_area",
                write="scratch",
                allow=["Read(/srv/shared/**)", "Read({workdir}/build)", "Edit({scratch}/out)"],
            ),
            id="an-edit-allow-the-other-only-reads",
        ),
        pytest.param(
            "linux",
            _rules(read="work_area", write="work_area", allow=["Edit(/srv/log:2026)"]),
            _rules(read="anywhere", write="anywhere"),
            _rules(read="work_area", write="work_area", allow=["Edit(/srv/log:2026)"]),
            id="posix-colons-are-ordinary-filenames",
        ),
        pytest.param(
            "linux",
            _rules(read="anywhere", write="scratch", allow=["Edit(a:/notes)"]),
            _rules(read="anywhere", write="work_area"),
            _rules(read="anywhere", write="scratch", allow=["Edit(a:/notes)"]),
            id="posix-drive-like-name-stays-relative-to-workdir",
        ),
        pytest.param(
            "win32",
            _rules(read="anywhere", write="scratch", allow=["Edit(a:/notes)"]),
            _rules(read="anywhere", write="work_area"),
            _rules(read="anywhere", write="scratch", allow=["Read(a:/notes)"]),
            id="windows-drive-root-is-outside-workdir",
        ),
        pytest.param(
            "win32",
            _rules(read="work_area", write="work_area", allow=["Edit(C:/logs/file:stream)"]),
            _rules(read="anywhere", write="anywhere"),
            _rules(read="work_area", write="work_area", allow=[]),
            id="windows-streams-still-need-an-explicit-allow",
        ),
    ],
)
def test_an_intersection_permits_only_what_both_permit(
    platform: str, first: PermissionRules | None, second: PermissionRules, expected: PermissionRules
) -> None:
    assert intersect_rule_sets(first, second, platform=platform) == expected


@pytest.mark.parametrize("written", ["work-dir", "work_dir", " Work dir "])
def test_a_preset_sets_the_bases_and_keeps_the_rules(written: str) -> None:
    custom = {"commands": "listed", "allow": ["Shell(npm test)"], "deny": ["Read(**/.env)"]}

    applied = apply_preset(preset_name(written), custom)

    assert applied == {
        "read": "work_area",
        "write": "work_area",
        "allow": ["Shell(npm test)"],
        "deny": ["Read(**/.env)"],
    }
    assert (matching_preset(_rules(**applied)), matching_preset(_rules(**custom))) == (
        "work_dir",
        "custom",
    )
    with pytest.raises(PermissionRulesError, match="full-access, work-dir or work-dir-read-only"):
        preset_name("everything")


def test_full_access_is_the_explicit_full_set() -> None:
    custom = {"read": "work_area", "write": "scratch", "deny": ["Read(**/.env)"]}

    applied = apply_preset("full_access", custom)

    # Every part is set, so the level overrides each part of a restrictive default.
    assert applied == {
        "read": "anywhere",
        "write": "anywhere",
        "commands": "any",
        "web": "any",
        "allow": [],
        "deny": [],
    }
    assert _rules(**applied) == _FULL_ACCESS and not _FULL_ACCESS.restricts
    assert [matching_preset(rules) for rules in (None, _rules(), _FULL_ACCESS)] == [
        "full_access"
    ] * 3
    # A deny rule makes a set restricted, even with every base at full access; allow
    # rules alone do not, as they only widen a narrowed base.
    assert matching_preset(_rules(**{**applied, "deny": ["Read(**/.env)"]})) == "custom"
    assert matching_preset(_rules(**{**applied, "allow": ["Shell(npm test)"]})) == "full_access"


def test_named_profiles_resolve_complete_policies() -> None:
    custom = {"Only this project": {"read": "work_area", "deny": ["Bash(git push *)"]}}
    catalog = permission_profile_catalog(custom)
    assert set(catalog) == {"restricted", "full_access", "Only this project"}
    assert resolve_permission_profile("full_access", custom) == _FULL_ACCESS
    assert catalog["restricted"] == {
        "read": "anywhere",
        "write": "work_area",
        "commands": "any",
        "web": "listed",
        "allow": [],
        "deny": [],
    }
    assert catalog["Only this project"] == {
        **catalog["restricted"],
        "read": "work_area",
        "deny": ["Shell(git push *)"],
    }
    assert resolve_permission_profile("Only this project", custom) == _rules(
        **catalog["Only this project"]
    )
    for missing in ("only this project", "work_dir", "work_dir_read_only"):
        with pytest.raises(PermissionRulesError):
            resolve_permission_profile(missing, custom)
    for reserved in ("restricted", "Full Access"):
        with pytest.raises(PermissionRulesError):
            permission_profile_catalog({reserved: {}})


def test_editor_bases_and_preview_use_the_same_normalization_and_write_limit() -> None:
    candidate = {"read": " Work Area ", "commands": "Listed"}
    rules = normalize_permission_rules(candidate)
    bases = editor_bases(candidate, None)
    assert (bases["read"]["value"], bases["read"]["source"]) == ("work_area", "own")
    assert (bases["commands"]["value"], bases["commands"]["source"]) == ("listed", "own")
    assert bases["write"]["value"] == "work_area"
    preview = describe_permission_rules(rules)
    assert preview["bases"] == {part: base["value"] for part, base in bases.items()}
    assert preview["write"] == ["{workdir}", "{scratch}"]


def test_a_description_expands_placeholders_and_lists_inactive_rules() -> None:
    rules = _rules(
        read="work_area",
        write="scratch",
        allow=["Edit(build/**)", "Read({project}/docs)", "Shell(npm test)"],
        deny=["Read(~/.ssh/**)"],
    )

    described = describe_permission_rules(
        rules,
        values={"workdir": "/srv/agent", "project": None, "home": "/home/me"},
        platform="linux",
    )

    assert described == {
        "source": "agent",
        "bases": {"read": "work_area", "write": "scratch", "commands": "any", "web": "any"},
        "workdir": "/srv/agent",
        "read": ["/srv/agent", "{scratch}", "/srv/agent/build/**"],
        "write": ["{scratch}", "/srv/agent/build/**"],
        "commands": None,
        "web": None,
        "deny": ["Read(/home/me/.ssh/**)"],
        # Without a Working Project, ``{project}`` has no value and the rule is dropped.
        "inactive": ["Read({project}/docs)"],
    }
