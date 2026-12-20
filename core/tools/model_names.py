"""Tool names as the Model sees them on this host, and names Models use instead.

The registry name identifies a Tool everywhere inside vBot: policies, Session
history, settings, Run events and Extension hooks. A Model can see a different
name when that name tells it more; the shell Tool is offered as ``powershell`` on
Windows, because a Tool called ``bash`` makes Models write bash syntax for a
PowerShell host. Chat renames at the Provider boundary in both directions, and
Model-facing text uses ``model_tool_name``.

Models also call Tools by names they were trained on elsewhere (``Read``,
``functions.bash``, ``Grep``, ``Task``) or misspell them (``powerhell``).
``called_tool_name`` maps such a name to the offered Tool it clearly means, so
the call runs instead of failing.
"""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Container

from core.utils.edit_distance import edit_distance

APPLY_PATCH_TOOL_NAME = "apply_patch"
BASH_TOOL_NAME = "bash"
CODE_MODE_TOOL_NAME = "code_mode"
EDIT_TOOL_NAME = "edit"
READ_TOOL_NAME = "read"
SUBAGENT_TOOL_NAME = "subagent"
WRITE_TOOL_NAME = "write"
EDIT_TOOL_NAMES = (APPLY_PATCH_TOOL_NAME, EDIT_TOOL_NAME, WRITE_TOOL_NAME)
SHELL_MODEL_NAME = "powershell" if os.name == "nt" else BASH_TOOL_NAME

_MODEL_NAMES = {BASH_TOOL_NAME: SHELL_MODEL_NAME} if SHELL_MODEL_NAME != BASH_TOOL_NAME else {}
_REGISTRY_NAMES = {model: name for name, model in _MODEL_NAMES.items()}

# Namespaces some Models put in front of a function name.
_WRAPPER_PREFIXES = ("functions.", "function.", "default_api.", "default_api:", "tools.", "tool.")
_SEPARATORS = re.compile(r"[\s_.:/-]+")
# Tool-call markup some Models leak into the name after it, such as DeepSeek's
# ``board_placeholder</｜DSML｜ parameter>\n<｜DSML｜ parameter name=``.
_LEAKED_MARKUP = re.compile(r"\s*</?[|｜A-Za-z].*", re.DOTALL)
# One typo in a shorter name (read, bash) too often spells a different word.
_TYPO_MIN_LENGTH = 5

# Names other agent harnesses give the same capability, keyed by their spelling
# without case and separators, with the Tools that provide it in order of
# preference. A name maps only to the first of them offered in the Model request;
# the target's own argument handling then decides whether the call runs.
_HARNESS_NAMES: dict[str, tuple[str, ...]] = {
    "computeraction": ("computer",),
    **dict.fromkeys(("todowrite", "writetodos"), ("update_plan",)),
    **dict.fromkeys(
        ("executecode", "codeexecution", "runcode", "codemode"),
        (CODE_MODE_TOOL_NAME,),
    ),
    **dict.fromkeys(
        (
            "shell",
            "sh",
            "zsh",
            "cmd",
            "pwsh",
            "powershell",
            "terminal",
            "exec",
            "execute",
            "executecommand",
            "execcommand",
            "runcommand",
            "runshellcommand",
            "shellcommand",
            "runterminalcmd",
            "runterminalcommand",
            "localshell",
            "containerexec",
        ),
        (BASH_TOOL_NAME,),
    ),
    **dict.fromkeys(
        ("readfile", "viewfile", "view", "cat", "openfile", "fileread", "readtextfile"),
        ("read",),
    ),
    **dict.fromkeys(
        (
            "edit",
            "editfile",
            "fileedit",
            "multiedit",
            "strreplace",
            "replace",
            "replaceinfile",
            "searchreplace",
            "searchandreplace",
            "strreplaceeditor",
            "strreplacebasededittool",
            "texteditor",
            "replacefilecontent",
        ),
        (EDIT_TOOL_NAME, APPLY_PATCH_TOOL_NAME),
    ),
    **dict.fromkeys(
        ("write", "writefile", "filewrite", "createfile", "writetofile"),
        (WRITE_TOOL_NAME, APPLY_PATCH_TOOL_NAME),
    ),
    **dict.fromkeys(("patch", "applydiff"), (APPLY_PATCH_TOOL_NAME,)),
    # Claude Code's shell companions (BashOutput, KillShell, TaskOutput, TaskStop),
    # OpenClaw's process, and the companion's own spellings.
    **dict.fromkeys(
        (
            "bashoutput",
            "killshell",
            "killbash",
            "taskoutput",
            "taskstop",
            "process",
            "shelljobs",
            "backgroundcommands",
            "backgroundtasks",
        ),
        ("background_tasks",),
    ),
    **dict.fromkeys(
        (
            "fetch",
            "fetchurl",
            "urlfetch",
            "readurl",
            "openurl",
            "browse",
            "browseurl",
            "fetchwebpage",
            "webextract",
            "tavilyextract",
        ),
        ("web_fetch",),
    ),
    **dict.fromkeys(
        (
            "searchweb",
            "googlesearch",
            "googlewebsearch",
            "internetsearch",
            "bingsearch",
            "bravesearch",
            "tavilysearch",
            "websearchexa",
        ),
        ("web_search",),
    ),
    **dict.fromkeys(
        (
            "task",
            "agent",
            "delegate",
            "delegatetask",
            "spawnagent",
            "spawnsubagent",
            "sessionsspawn",
        ),
        ("subagent",),
    ),
    **dict.fromkeys(
        (
            "loadskill",
            "useskill",
            "skillview",
            "readskill",
            "skilllist",
            "skillslist",
            "listskills",
        ),
        ("skill",),
    ),
    **dict.fromkeys(
        (
            "viewimage",
            "readimage",
            "describeimage",
            "imageanalysis",
            "vision",
            "visionanalyze",
        ),
        ("analyze_image",),
    ),
    **dict.fromkeys(("createimage", "imagegen"), ("generate_image",)),
    **dict.fromkeys(("tts", "speak"), ("generate_speech",)),
    **dict.fromkeys(("messagesession", "peersessions"), ("peer_session",)),
}


def model_tool_name(name: str, *, shell_name: str | None = None) -> str:
    """Return the name the Model sees for the registry Tool ``name``."""
    if name == BASH_TOOL_NAME and shell_name is not None:
        return shell_name
    return _MODEL_NAMES.get(name, name)


def registry_tool_name(name: str) -> str:
    """Return the registry name for a Tool name the Model used."""
    return _REGISTRY_NAMES.get(name, name)


def reserved_model_name(name: str) -> bool:
    """Whether ``name`` is how the Model sees another Tool on this host."""
    return name in _REGISTRY_NAMES


def called_tool_name(
    name: str,
    offered: Collection[str],
    *,
    registered: Container[str] = (),
    arguments: object = None,
    shell_name: str | None = None,
) -> str:
    """Resolve a Model call before scheduling, authorization and persistence."""
    if shell_name == name and BASH_TOOL_NAME in offered:
        return BASH_TOOL_NAME
    resolved = _called_name(name, offered, registered=registered)
    if (
        resolved == "computer"
        and resolved in offered
        and "computer_batch" in offered
        and isinstance(arguments, dict)
        and isinstance(arguments.get("actions"), list)
        and arguments.keys() <= {"actions", "computer_id", "window_id"}
    ):
        return "computer_batch"
    return resolved


def _called_name(name: str, offered: Collection[str], *, registered: Container[str]) -> str:
    """Return the offered Tool that the called ``name`` clearly means, else ``name``.

    ``offered`` holds the registry names of the Tools in the Model request. A
    registered name is never remapped, even when it was not offered: it names a
    real Tool, and dispatch explains why that Tool cannot run. Otherwise
    tool-call markup leaked after the name is cut off, and the rest is resolved
    like any called name or comes back as the name. A namespace prefix, case and
    separators are ignored, and a name another harness uses for the same
    capability maps to the offered vBot Tool. Any other name maps to the one
    offered Tool it misspells by a single character.
    """
    if name in offered or name in registered:
        return name
    markup = _LEAKED_MARKUP.search(name)
    if markup is not None and markup.start() > 0 and name[: markup.start()].strip():
        return _called_name(name[: markup.start()].strip(), offered, registered=registered)
    bare = name.strip()
    for prefix in _WRAPPER_PREFIXES:
        if bare.casefold().startswith(prefix):
            bare = bare[len(prefix) :]
            break
    bare = bare.removesuffix("()")
    if bare in registered:
        return bare
    if registry_tool_name(bare) in offered:
        return registry_tool_name(bare)
    key = _spelling_key(bare)
    same_spelling = {
        tool
        for tool in offered
        if key in (_spelling_key(tool), _spelling_key(model_tool_name(tool)))
    }
    if same_spelling:
        return same_spelling.pop() if len(same_spelling) == 1 else name
    targets = _HARNESS_NAMES.get(key)
    if targets is not None:
        return next((target for target in targets if target in offered), name)
    misspelled = {
        tool
        for tool in offered
        if any(
            len(spelling) >= _TYPO_MIN_LENGTH and edit_distance(key, spelling, 1) == 1
            for spelling in (_spelling_key(tool), _spelling_key(model_tool_name(tool)))
        )
    }
    return misspelled.pop() if len(misspelled) == 1 else name


def _spelling_key(name: str) -> str:
    return _SEPARATORS.sub("", name).casefold()
