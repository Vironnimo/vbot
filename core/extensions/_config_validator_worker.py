"""Run one offline Extension validator. Only its report is returned to Doctor."""

from __future__ import annotations

import importlib
import json
import os
import sys
import types
from pathlib import Path


def main() -> None:
    # The child may use packaged Python or a development install with user-site
    # dependencies. Import vBot from the same checkout or release as Doctor.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from core.config_validation import JsonValidationReport

    root, entry, document, managed_site = sys.argv[1:]
    if managed_site and managed_site not in sys.path:
        # Match runtime precedence without executing .pth files in the managed site.
        sys.path.append(managed_site)
    path = Path(document)
    namespace = "_vbot_config_validator"
    package = types.ModuleType(namespace)
    package.__path__ = [root]
    sys.modules[namespace] = package
    module_name, function = entry.split(":")
    # Reserve the report descriptor. Even native writes to stdout from the
    # imported module must not corrupt the report or print private values.
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as output, open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        try:
            validator = getattr(importlib.import_module(f"{namespace}.{module_name}"), function)
        except Exception:
            json.dump({"failure": "load"}, output)
            return
        try:
            report = validator(path)
            if not isinstance(report, JsonValidationReport) or report.file_path != path:
                raise ValueError
            items = [[d.severity, d.path, d.message, d.code] for d in report.diagnostics]
            payload = json.dumps({"exists": report.exists, "diagnostics": items})
        except Exception:
            json.dump({"failure": "validate"}, output)
            return
        output.write(payload)


if __name__ == "__main__":
    main()
