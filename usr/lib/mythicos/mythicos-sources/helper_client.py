"""Unprivileged side of the privileged helper."""
import json
import os
import subprocess

HELPER = "/usr/lib/mythicos/mythicos-sources/helper"


class HelperError(Exception):
    pass


class HelperCancelled(HelperError):
    """The user closed the authentication dialog."""


def _run_blocking(argv, data):
    process = subprocess.run(argv, input=data, stdout=subprocess.PIPE)
    return process.returncode, process.stdout


def call(action, params=None, runner=_run_blocking):
    argv = [HELPER, action]
    if os.geteuid() != 0:
        argv.insert(0, "/usr/bin/pkexec")
    code, output = runner(argv, json.dumps(params or {}).encode())
    # pkexec: 126 = dialog dismissed, 127 = not authorized
    if argv[0].endswith("pkexec") and code == 126:
        raise HelperCancelled()
    try:
        result = json.loads(output.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise HelperError("pkexec / helper: exit status %d" % code)
    if code != 0:
        raise HelperError(result.get("error", "exit status %d" % code))
    return result
