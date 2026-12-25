#!/usr/bin/env python3
"""Dispatch a synced hook using this device's installed Workspace Agent."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from install_workspace import CLIENTS, InstallError, Plan, portable_command, update_settings
from workspace_agent import Workspace
from workspace_records import has_workspace_entries, read_registration
from workspace_start import locate


def dispatch(client, identifier, payload):
    cwd = Path(payload["cwd"])
    if not cwd.is_absolute():
        return {}
    cwd = cwd.resolve(strict=True)
    if not cwd.is_dir() or cwd in (Path.home().resolve(), Path(cwd.anchor)):
        return {}
    root = locate(cwd)
    if not has_workspace_entries(root):
        return {}
    # Hold registration steady through dispatch, including a concurrent uninstall or move.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        _, manifest = read_registration(root)
        record = manifest["clients"].get(client)
        command = portable_command(identifier, client)
        if manifest["workspace_id"] != identifier or not record or record["command"] != command:
            return {}
        # A client can still hold an old command while the shared settings are being replaced.
        plan = Plan(root)
        update_settings(plan, root / CLIENTS[client][0], client, record, command, True)
        if plan.changes:
            return {}
        return Workspace(root).hook(client, payload)
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", choices=CLIENTS)
    parser.add_argument("workspace_id")
    args = parser.parse_args()
    try:
        result = dispatch(args.client, args.workspace_id, json.load(sys.stdin))
    except (InstallError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        result = {"systemMessage": f"Workspace Agent could not process the hook: {type(exc).__name__}"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
