"""CLI grammar for chat and the interactive terminal."""

from __future__ import annotations

import argparse

from cli._parser_agents import DEFAULT_CHAT_AGENT
from cli._parser_common import (
    AREA_HELP,
    _add_ssh_directory,
    _add_target_arguments,
    _add_text_file_argument,
    _add_wait_argument,
)
from core.providers.reasoning import THINKING_EFFORT_ORDER


def _add_tui_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "tui",
        help=AREA_HELP["tui"],
        description=(
            "Open the full-screen terminal chat for conversations and background activity. "
            "Requires an interactive terminal. Use vbot chat for one message or piped input. "
            "Closing the TUI leaves server Runs running. Example: vbot tui --agent coder@vbot"
        ),
    )
    parser.add_argument(
        "--agent",
        metavar="<agent>",
        help="Agent as agent or agent@project. Omit to select an Agent in the TUI.",
    )
    target = parser.add_mutually_exclusive_group()
    _add_ssh_directory(target)
    target.add_argument(
        "--session",
        metavar="<session-id>",
        help="Open an existing Session. Omit to select or start a conversation in the TUI.",
    )
    target.add_argument(
        "--project",
        metavar="<project-id>",
        help="Working Project for a new conversation. Omit for the Agent's default Project.",
    )
    _add_target_arguments(parser)


def _add_chat_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    chat_parser = subparsers.add_parser(
        "chat",
        help=AREA_HELP["chat"],
        description=(
            f"{AREA_HELP['chat']}. Without -c or --session the message starts a new "
            "Session; the server creates it only for a message it accepts. "
            "--model, --thinking-effort, --temperature and --top-p are saved on the "
            "Session and apply to its later messages too. The answer goes to stdout; "
            "Tool calls and retries are reported on stderr. Without a message in an "
            "interactive terminal, it opens vbot tui for the Agent instead. "
            'Example: vbot chat --agent coder@vbot -c "Continue with the next step"'
        ),
    )
    _add_wait_argument(chat_parser)
    message = chat_parser.add_mutually_exclusive_group()
    message.add_argument(
        "prompt",
        nargs="?",
        metavar="<prompt>",
        help=(
            "Message to send. With - or when omitted, the message is read from piped stdin; "
            "omitted in an interactive terminal, vbot tui opens instead"
        ),
    )
    _add_text_file_argument(message, content="message text", dest="prompt_file")
    chat_parser.add_argument(
        "--command",
        dest="slash_command",
        action="store_true",
        help="Execute the input as a vBot Slash Command, such as /status. In an Agent Run, "
        "omit to send the input as a message.",
    )
    chat_parser.add_argument(
        "--agent",
        default=DEFAULT_CHAT_AGENT,
        metavar="<agent>",
        help=f"Agent as agent or agent@project (default: {DEFAULT_CHAT_AGENT})",
    )
    session_choice = chat_parser.add_mutually_exclusive_group()
    _add_ssh_directory(session_choice)
    session_choice.add_argument(
        "-c",
        "--continue",
        dest="continue_latest",
        action="store_true",
        help=(
            "Continue the Agent's most recently active conversation Session "
            "(a new Session when it has none)"
        ),
    )
    session_choice.add_argument(
        "--session", metavar="<session-id>", help="Continue this Session of the Agent"
    )
    session_choice.add_argument("--resume", dest="session", help=argparse.SUPPRESS)
    session_choice.add_argument(
        "--project",
        dest="working_project",
        metavar="<project-id>",
        help=(
            "Start the new Session in this Project; it keeps working there "
            "(default: the Agent's default Project)"
        ),
    )
    session_choice.add_argument(
        "--workspace",
        action="store_true",
        help="Start the new Session in the Agent's Workspace instead of its default Project",
    )
    chat_parser.add_argument(
        "--ephemeral",
        action="store_true",
        help=(
            "Start a throwaway Session: it never becomes the Agent's current Session, "
            "is not listed, searched or reviewed for learning, gets no generated title, "
            "and is deleted permanently 24 hours after its last message. Continue it "
            "with --session until then. Omit for a normal Session."
        ),
    )
    for alias in ("--temporary", "--temp"):
        chat_parser.add_argument(
            alias, dest="ephemeral", action="store_true", help=argparse.SUPPRESS
        )
    chat_parser.add_argument(
        "--attach",
        dest="attachments",
        action="append",
        default=[],
        metavar="<path>",
        help=(
            "Local file to send with the message, such as an image, a PDF or a text "
            "file; repeat it for several files. Omit to send only text."
        ),
    )
    chat_parser.add_argument(
        "--model",
        metavar="<provider/model-id>",
        help="Model for this Session, as <provider>/<model-id>",
    )
    chat_parser.add_argument(
        "--thinking-effort",
        choices=THINKING_EFFORT_ORDER,
        help="Reasoning effort for this Session",
    )
    chat_parser.add_argument(
        "--temperature",
        type=float,
        metavar="<0.0-2.0>",
        help="Sampling temperature for this Session",
    )
    chat_parser.add_argument(
        "--top-p",
        type=float,
        metavar="<0.0-1.0>",
        help="Nucleus sampling top_p for this Session",
    )
    chat_parser.add_argument(
        "--json",
        action="store_true",
        help="Print one JSON object with the answer, Tool calls and Usage instead of text",
    )
    _add_target_arguments(chat_parser)
