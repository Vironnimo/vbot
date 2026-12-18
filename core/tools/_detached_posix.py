"""Short-lived parent for an independent Bash process. Run by file path with -I -S.

Only this parent speaks to vBot. It exits after reporting startup, leaving the
system reaper to collect the child whether vBot is still running or not.
"""

import json
import os
import subprocess
import sys


def main() -> None:
    argv, cwd, env, grace = json.load(sys.stdin)
    try:
        child = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        print(json.dumps({"errno": error.errno}), flush=True)
        return
    try:
        code: int | None = child.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        code = None
    print(json.dumps({"pid": child.pid, "exit_code": code}), flush=True)
    # A running child deliberately outlives its Popen object.
    os._exit(0)


if __name__ == "__main__":
    main()
