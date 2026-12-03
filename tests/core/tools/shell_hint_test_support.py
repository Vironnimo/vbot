"""Shared sample failure reports and full-access shell hint lookup."""

from __future__ import annotations

from functools import partial

from core.permissions import PermissionBoundary
from core.tools import shell_hints

# Hints for a Session with full access; a case with rules passes its own permissions.
annotate_failure = partial(
    shell_hints.annotate_failure, permissions=PermissionBoundary.UNRESTRICTED
)
NOT_RECOGNIZED = (
    "{name}: The term '{name}' is not recognized as a name of a cmdlet, function, script "
    "file, or executable program."
)
# pwsh on a German host, with its own quote characters.
NOT_RECOGNIZED_DE = (
    "{name}: Der Begriff \u201e{name}\u201c wird nicht als Name eines Cmdlets, einer "
    "Funktion, einer Skriptdatei oder eines ausf\u00fchrbaren Programms erkannt."
)
PYTHON_FAILED = ("python.exe exited with code 1",)
