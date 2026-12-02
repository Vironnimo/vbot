"""CLI grammar for user-owned permission decisions."""

from __future__ import annotations

import argparse

from cli._parser_common import _add_command_parser


def add_permission_profile_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    group = subparsers.add_parser(
        "permission-profiles", help="Manage named Agent permission profiles"
    )
    actions = group.add_subparsers(dest="command", required=True)
    for action, description in (
        ("list", "List the built-in and custom profiles available to Agents"),
        ("show", "Show the file, command and network rules for one profile"),
        ("save", "Create or replace a custom profile for all Agents using its name"),
        ("delete", "Delete a custom profile"),
    ):
        parser = _add_command_parser(actions, action, description)
        if action != "list":
            parser.add_argument("name", help="Exact profile name")
        else:
            parser.add_argument(
                "--limit", type=int, default=40, help="Profiles per page, 1-200. Omit for 40."
            )
            parser.add_argument(
                "--all", action="store_true", help="Show every profile from this offset."
            )
            parser.add_argument(
                "--offset", type=int, default=0, help="Profiles to skip. Omit for 0."
            )
        if action == "save":
            rules = parser.add_mutually_exclusive_group(required=True)
            rules.add_argument(
                "--file",
                help="Path to a JSON Permission Rules object. "
                "Omitted fields take their values from the restricted profile.",
            )
            rules.add_argument(
                "--stdin",
                action="store_true",
                help="Read the Permission Rules as one UTF-8 JSON object from stdin.",
            )
        parser.add_argument("--json", action="store_true", help="Print the result as JSON")


def _add_approval_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    group = subparsers.add_parser(
        "approvals", help="Inspect and answer waiting Tool permission requests"
    )
    actions = group.add_subparsers(dest="command", required=True)
    listing = _add_command_parser(
        actions, "list", "List pending permission requests", example="approvals list"
    )
    listing.add_argument(
        "--limit", type=int, default=20, help="Requests per page, 1-200. Omit for 20."
    )
    listing.add_argument(
        "--all", action="store_true", help="Show every pending request from this offset."
    )
    listing.add_argument("--offset", type=int, default=0, help="Requests to skip. Omit for 0.")
    listing.add_argument("--json", action="store_true", help="Print the snapshot page as JSON")
    for action, description in (
        ("show", "Show the exact prepared call and requested extra access"),
        ("allow", "Allow this prepared call once or remember a Session grant; user-only"),
        ("reject", "Reject the requested extra access for its Run; user-only"),
    ):
        parser = _add_command_parser(
            actions, action, description, example=f"approvals {action} <request-id>"
        )
        parser.add_argument("id", metavar="<request-id>", help="Exact id from approvals list")
        parser.add_argument("--json", action="store_true", help="Print the complete result as JSON")
        if action == "allow":
            grant = parser.add_mutually_exclusive_group()
            grant.add_argument(
                "--remember",
                action="append",
                metavar="<rule>",
                help="Remember this allow rule for the requesting Session. "
                "Repeat for more rules. Omit for this call only.",
            )
            grant.add_argument(
                "--read-folder",
                help="Remember an offered read folder from approvals show for this Session "
                "on the executing Computer.",
            )


def add_session_permission_parsers(
    actions: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    for action, description in (
        ("show", "Show effective Permission Rules, inherited limits and saved Session grants"),
        ("set", "Set the Session's Permission Profile or return to its Agent's rules; user-only"),
        ("revoke", "Remove a saved allow rule or read folder from the Session; user-only"),
    ):
        example = {
            "show": "session permissions show assistant <session-id>",
            "set": "session permissions set assistant <session-id> --profile restricted",
            "revoke": 'session permissions revoke assistant <session-id> --rule "Read(/notes)"',
        }[action]
        parser = _add_command_parser(actions, "permissions-" + action, description, example=example)
        parser.add_argument("agent", help="Agent or agent@project owning the Session.")
        parser.add_argument("session", metavar="<session-id>", help="Exact id from session list.")
        parser.add_argument("--json", action="store_true", help="Print the server result as JSON")
        if action == "set":
            choice = parser.add_mutually_exclusive_group(required=True)
            choice.add_argument("--profile", help="Exact name from permission-profiles list.")
            choice.add_argument(
                "--inherit", action="store_true", help="Return to the Agent's rules."
            )
            parser.add_argument(
                "--ceiling-revision",
                help="When choosing Full Access, lift the inherited limit with the revision "
                "from session permissions show. "
                "With a stored limit, Full Access requires its revision.",
            )
        if action == "revoke":
            grant = parser.add_mutually_exclusive_group(required=True)
            grant.add_argument(
                "--rule", action="append", help="Remove this saved rule. Repeat for more rules."
            )
            grant.add_argument("--read-folder", help="Remove this saved read folder.")
            parser.add_argument(
                "--computer", help="Computer id of the saved read folder. Omit for the server."
            )
